"""测试用的假服务：假 Polymarket 和假币安。

两者都实现 handle(method, path, query, headers, body) -> (status, body)，
既可以通过 FakeSession 在进程内直接调用（快、可控），也可以用 serve() 起成真正的
HTTP 服务，让程序走完整的网络栈。

假币安按官方文档的格式应答，并且像真的一样校验签名、时间戳、数量精度、最小名义价值、
持仓模式，这样程序发出的请求只要有一处不合规就会在测试里暴露出来。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse

Reply = Tuple[int, Any]


class FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> Any:
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body


class FakeSession:
    """requests.Session 的替身：不走网络，直接把请求交给假服务。"""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.headers: Dict[str, str] = {}
        self.proxies: Dict[str, str] = {}

    def request(self, method: str, url: str, params: Any = None, json: Any = None,
                headers: Any = None, timeout: Any = None) -> FakeResponse:
        parsed = urlparse(url)
        query = parsed.query
        if params:
            query = (query + "&" if query else "") + urlencode(params)
        status, body = self.service.handle(method, parsed.path, query, dict(headers or {}), json)
        return FakeResponse(status, body)


@contextmanager
def serve(service: Any) -> Iterator[str]:
    """把假服务起成本机 HTTP 服务，yield 它的地址。"""

    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
            status, payload = service.handle(method, parsed.path, parsed.query, dict(self.headers.items()), body)
            data = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, *args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


# --------------------------------------------------------------------------- Polymarket


class FakePolymarket:
    def __init__(self, events: List[Dict[str, Any]]) -> None:
        self.events = events  # Gamma /events 的原始返回
        self.books: Dict[str, Dict[str, Any]] = {}  # token -> CLOB 盘口原始格式
        self.lasts: Dict[str, str] = {}
        self.history: Dict[str, List[Dict[str, Any]]] = {}
        self.fail_books = 0  # 接下来多少次盘口请求返回 500
        self.calls: List[Tuple[str, str]] = []
        self.before_books: Optional[Callable[[], None]] = None  # 每次取盘口前调用，用来推进剧本

    # ---- 测试里用来摆盘口

    def set_book(self, token: str, bid: Optional[float], ask: Optional[float], size: float = 1000.0,
                 last: Optional[float] = None) -> None:
        self.books[token] = {
            "market": "0xfake",
            "asset_id": token,
            "timestamp": str(int(time.time() * 1000)),
            "hash": "x",
            "bids": [{"price": "%.3f" % bid, "size": str(size)}] if bid is not None else [],
            "asks": [{"price": "%.3f" % ask, "size": str(size)}] if ask is not None else [],
            "min_order_size": "5",
            "tick_size": "0.01",
            "neg_risk": False,
            "last_trade_price": "0.5",
        }
        if last is not None:
            self.lasts[token] = "%.3f" % last

    def close_market(self, title: str) -> None:
        for event in self.events:
            for market in event["markets"]:
                if market.get("groupItemTitle") == title:
                    market["closed"] = True
                    market["acceptingOrders"] = False
                    for token in json.loads(market["clobTokenIds"]):
                        self.books.pop(token, None)

    def token(self, title: str, outcome: str = "Yes") -> str:
        for event in self.events:
            for market in event["markets"]:
                if market.get("groupItemTitle") == title:
                    outcomes = json.loads(market["outcomes"])
                    return json.loads(market["clobTokenIds"])[outcomes.index(outcome)]
        raise KeyError(title)

    # ---- 接口

    def handle(self, method: str, path: str, query: str, headers: Dict[str, str], body: Any) -> Reply:
        self.calls.append((method, path))
        params = dict(parse_qsl(query))
        if path == "/events":
            return 200, [e for e in self.events if e.get("slug") == params.get("slug")]
        if path == "/markets":
            hits = []
            for event in self.events:
                for market in event["markets"]:
                    if market.get("slug") == params.get("slug"):
                        hits.append(dict(market, events=[{"slug": event["slug"]}]))
            return 200, hits
        if path == "/books":
            if self.before_books:
                self.before_books()
            if self.fail_books > 0:
                self.fail_books -= 1
                return 500, "upstream error"
            wanted = [item["token_id"] for item in body or []]
            return 200, [self.books[t] for t in wanted if t in self.books]
        if path == "/last-trades-prices":
            wanted = [item["token_id"] for item in body or []]
            return 200, [{"price": self.lasts[t], "side": "BUY", "token_id": t} for t in wanted if t in self.lasts]
        if path == "/prices-history":
            return 200, {"history": self.history.get(params.get("market", ""), [])}
        return 404, {"error": "not found"}


# --------------------------------------------------------------------------- Binance


def _symbol(symbol: str, base: str, step: str, min_qty: str, max_qty: str, min_notional: str,
            status: str = "TRADING") -> Dict[str, Any]:
    return {
        "symbol": symbol, "pair": symbol, "contractType": "PERPETUAL", "status": status,
        "baseAsset": base, "quoteAsset": "USDT", "marginAsset": "USDT",
        "pricePrecision": 4, "quantityPrecision": 0,
        "filters": [
            {"filterType": "PRICE_FILTER", "minPrice": "0.0001", "maxPrice": "200", "tickSize": "0.0001"},
            {"filterType": "LOT_SIZE", "minQty": min_qty, "maxQty": "10000000", "stepSize": step},
            {"filterType": "MARKET_LOT_SIZE", "minQty": min_qty, "maxQty": max_qty, "stepSize": step},
            {"filterType": "MAX_NUM_ORDERS", "limit": 200},
            {"filterType": "MIN_NOTIONAL", "notional": min_notional},
            {"filterType": "PERCENT_PRICE", "multiplierUp": "1.1500", "multiplierDown": "0.8500", "multiplierDecimal": "4"},
        ],
    }


class FakeBinance:
    API_KEY = "test-key"
    API_SECRET = "test-secret"

    def __init__(self) -> None:
        self.symbols = {
            # 与币安公告一致：PREDICTUSDT 最小下单 1 个、最小名义价值 5 USDT
            "PREDICTUSDT": _symbol("PREDICTUSDT", "PREDICT", "1", "1", "100000", "5"),
            "BTCUSDT": _symbol("BTCUSDT", "BTC", "0.001", "0.001", "120", "100"),
        }
        self.prices = {"PREDICTUSDT": "0.1234", "BTCUSDT": "90000.10"}
        self.max_leverage = {"PREDICTUSDT": 5, "BTCUSDT": 125}
        self.margin_type = {"PREDICTUSDT": "CROSSED", "BTCUSDT": "CROSSED"}
        self.leverage: Dict[str, int] = {}
        self.hedge = False
        self.clock_skew_ms = 0  # 币安服务器时间相对本机的偏差
        self.geo_blocked = False
        self.orders: Dict[str, Dict[str, Any]] = {}  # clientOrderId -> 订单
        self.test_orders: List[Dict[str, str]] = []
        self.script: List[str] = []  # 接下来几次 POST /fapi/v1/order 的特殊行为
        self.lookup_script: List[str] = []  # 接下来几次 GET /fapi/v1/order 的特殊行为
        self.calls: List[Tuple[str, str, Dict[str, str]]] = []
        self._next_id = 1000

    # ---- 测试里用来查看发生了什么

    def paths(self, method: Optional[str] = None) -> List[str]:
        return [p for m, p, _ in self.calls if method is None or m == method]

    def signed_writes(self) -> List[Tuple[str, str, Dict[str, str]]]:
        return [c for c in self.calls if c[0] == "POST"]

    # ---- 校验

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self.clock_skew_ms

    def _auth(self, query: str, params: Dict[str, str], headers: Dict[str, str]) -> Optional[Reply]:
        key = {k.lower(): v for k, v in headers.items()}.get("x-mbx-apikey")
        if key != self.API_KEY:
            return 401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}
        payload, sep, signature = query.rpartition("&signature=")
        if not sep:
            return 400, {"code": -1102, "msg": "Mandatory parameter 'signature' was not sent, was empty/null, or malformed."}
        expected = hmac.new(self.API_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return 400, {"code": -1022, "msg": "Signature for this request is not valid."}
        try:
            timestamp = int(params["timestamp"])
            recv_window = int(params.get("recvWindow", "5000"))
        except (KeyError, ValueError):
            return 400, {"code": -1102, "msg": "Mandatory parameter 'timestamp' was not sent, was empty/null, or malformed."}
        now = self._now_ms()
        if timestamp > now + 1000 or now - timestamp > recv_window:
            return 400, {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}
        return None

    def _check_order(self, params: Dict[str, str]) -> Optional[Reply]:
        spec = self.symbols.get(params.get("symbol", ""))
        if spec is None:
            return 400, {"code": -1121, "msg": "Invalid symbol."}
        if params.get("side") not in ("BUY", "SELL"):
            return 400, {"code": -1117, "msg": "Invalid side."}
        if params.get("type") != "MARKET":
            return 400, {"code": -1116, "msg": "Invalid orderType."}
        try:
            quantity = Decimal(params["quantity"])
        except Exception:  # noqa: BLE001
            return 400, {"code": -1102, "msg": "Mandatory parameter 'quantity' was not sent, was empty/null, or malformed."}
        lot = next(f for f in spec["filters"] if f["filterType"] == "MARKET_LOT_SIZE")
        if quantity % Decimal(lot["stepSize"]) != 0:
            return 400, {"code": -1111, "msg": "Precision is over the maximum defined for this asset."}
        if quantity < Decimal(lot["minQty"]):
            return 400, {"code": -4003, "msg": "Quantity less than or equal to zero."}
        if quantity > Decimal(lot["maxQty"]):
            return 400, {"code": -4005, "msg": "Quantity greater than max quantity."}
        notional = next(f for f in spec["filters"] if f["filterType"] == "MIN_NOTIONAL")["notional"]
        if quantity * Decimal(self.prices[spec["symbol"]]) < Decimal(notional):
            return 400, {"code": -4164, "msg": "Order's notional must be no smaller than %s (unless you choose reduce only)." % notional}
        position_side = params.get("positionSide")
        if self.hedge and position_side not in ("LONG", "SHORT"):
            return 400, {"code": -4061, "msg": "Order's position side does not match user's setting."}
        if not self.hedge and position_side not in (None, "BOTH"):
            return 400, {"code": -4061, "msg": "Order's position side does not match user's setting."}
        if "reduceOnly" in params and self.hedge:
            return 400, {"code": -1106, "msg": "Parameter 'reduceonly' sent when not required."}
        return None

    def _accept(self, params: Dict[str, str]) -> Dict[str, Any]:
        price = Decimal(self.prices[params["symbol"]])
        quantity = Decimal(params["quantity"])
        self._next_id += 1
        order = {
            "orderId": self._next_id,
            "symbol": params["symbol"],
            "status": "FILLED",
            "clientOrderId": params.get("newClientOrderId") or "auto%d" % self._next_id,
            "price": "0",
            "avgPrice": str(price),
            "origQty": params["quantity"],
            "executedQty": params["quantity"],
            "cumQty": params["quantity"],
            "cumQuote": str(price * quantity),
            "timeInForce": "GTC",
            "type": "MARKET",
            "reduceOnly": False,
            "closePosition": False,
            "side": params["side"],
            "positionSide": params.get("positionSide", "BOTH"),
            "stopPrice": "0",
            "workingType": "CONTRACT_PRICE",
            "priceProtect": False,
            "origType": "MARKET",
            "updateTime": self._now_ms(),
        }
        self.orders[order["clientOrderId"]] = order
        return order

    # ---- 接口

    def handle(self, method: str, path: str, query: str, headers: Dict[str, str], body: Any) -> Reply:
        params = dict(parse_qsl(query))
        self.calls.append((method, path, params))
        if self.geo_blocked:
            return 451, {"code": 0, "msg": "Service unavailable from a restricted location according to 'b. Eligibility'."}

        if path == "/fapi/v1/time":
            return 200, {"serverTime": self._now_ms()}
        if path == "/fapi/v1/exchangeInfo":
            return 200, {"timezone": "UTC", "serverTime": self._now_ms(), "symbols": list(self.symbols.values())}
        if path == "/fapi/v1/ticker/price":
            symbol = params.get("symbol", "")
            if symbol not in self.prices:
                return 400, {"code": -1121, "msg": "Invalid symbol."}
            return 200, {"symbol": symbol, "price": self.prices[symbol], "time": self._now_ms()}

        denied = self._auth(query, params, headers)
        if denied:
            return denied

        if path == "/fapi/v1/positionSide/dual" and method == "GET":
            return 200, {"dualSidePosition": self.hedge}
        if path == "/fapi/v3/balance":
            return 200, [
                {"accountAlias": "x", "asset": "BNB", "balance": "0", "availableBalance": "0"},
                {"accountAlias": "x", "asset": "USDT", "balance": "1000.5", "availableBalance": "1000.50000000"},
            ]
        if path == "/fapi/v1/leverage" and method == "POST":
            symbol, leverage = params.get("symbol", ""), int(params.get("leverage", "0"))
            if symbol not in self.symbols:
                return 400, {"code": -1121, "msg": "Invalid symbol."}
            if not 1 <= leverage <= self.max_leverage[symbol]:
                return 400, {"code": -4028, "msg": "Leverage %d is not valid" % leverage}
            self.leverage[symbol] = leverage
            return 200, {"leverage": leverage, "maxNotionalValue": "1000000", "symbol": symbol}
        if path == "/fapi/v1/marginType" and method == "POST":
            symbol, margin_type = params.get("symbol", ""), params.get("marginType", "")
            if margin_type not in ("ISOLATED", "CROSSED"):
                return 400, {"code": -4000, "msg": "Invalid margin type."}
            if self.margin_type.get(symbol) == margin_type:
                return 400, {"code": -4046, "msg": "No need to change margin type."}
            self.margin_type[symbol] = margin_type
            return 200, {"code": 200, "msg": "success"}
        if path == "/fapi/v1/order/test" and method == "POST":
            rejected = self._check_order(params)
            if rejected:
                return rejected
            self.test_orders.append(params)
            return 200, {}
        if path == "/fapi/v1/order" and method == "POST":
            behaviour = self.script.pop(0) if self.script else ""
            if behaviour == "bad_timestamp":
                return 400, {"code": -1021, "msg": "Timestamp for this request is outside of the recvWindow."}
            if behaviour == "margin":
                return 400, {"code": -2019, "msg": "Margin is insufficient."}
            if behaviour == "down":
                return 503, {"code": -1001, "msg": "Service Unavailable."}
            rejected = self._check_order(params)
            if rejected:
                return rejected
            order = self._accept(params)
            if behaviour == "lost_reply":  # 订单其实进去了，但回应丢了
                return 503, {"code": -1007, "msg": "Unknown error, please check your request or try again later."}
            return 200, order
        if path == "/fapi/v1/order" and method == "GET":
            behaviour = self.lookup_script.pop(0) if self.lookup_script else ""
            if behaviour == "down":
                return 503, {"code": -1001, "msg": "Service Unavailable."}
            order = self.orders.get(params.get("origClientOrderId", ""))
            if order is None or behaviour == "not_yet":
                return 400, {"code": -2013, "msg": "Order does not exist."}
            return 200, order
        return 404, {"code": -1000, "msg": "unknown path %s" % path}
