"""币安 U 本位合约（USDⓈ-M Futures）下单。

BinanceFutures 是薄薄一层 REST 封装；Trader 负责把配置里的一笔下单设置变成真实订单：
换算数量、按交易规则取整、处理对冲/单向持仓模式，以及"请求发出去了但没收到回应"时
先查单再决定要不要重发，避免重复开仓。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests

from .config import OrderSpec, _plain

log = logging.getLogger("polytrigger")

# 这些错误码表示请求本身没问题、换个参数重试即可
_ERR_TIMESTAMP = -1021  # 时间戳超出 recvWindow
_ERR_POSITION_SIDE = -4061  # positionSide 与账户持仓模式不符
_ERR_NO_ORDER = -2013  # 订单不存在
_ERR_SAME_MARGIN_TYPE = -4046  # 保证金模式已经是目标值


class BinanceError(Exception):
    """币安明确拒绝了请求（或程序自身的检查没通过）。"""

    def __init__(self, message: str, status: Optional[int] = None, code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class BinanceUnknown(BinanceError):
    """请求可能已经到达币安，但结果未知（超时、断线、5xx）。下单时必须先查单再决定是否重发。"""


def _dec(value: Any, default: str = "0") -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


@dataclass
class SymbolSpec:
    symbol: str
    status: str
    step: Decimal  # 市价单数量步长
    min_qty: Decimal
    max_qty: Decimal  # 0 = 不限
    min_notional: Decimal

    @classmethod
    def from_api(cls, raw: Dict[str, Any]) -> "SymbolSpec":
        filters = {f.get("filterType"): f for f in raw.get("filters", []) if isinstance(f, dict)}
        lot = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", {})
        step = _dec(market_lot.get("stepSize"))
        if step <= 0:
            step = _dec(lot.get("stepSize"))
        min_qty = _dec(market_lot.get("minQty"))
        if min_qty <= 0:
            min_qty = _dec(lot.get("minQty"))
        max_qty = _dec(market_lot.get("maxQty"))
        if max_qty <= 0:
            max_qty = _dec(lot.get("maxQty"))
        return cls(
            symbol=str(raw.get("symbol") or ""),
            status=str(raw.get("status") or ""),
            step=step,
            min_qty=min_qty,
            max_qty=max_qty,
            min_notional=_dec(filters.get("MIN_NOTIONAL", {}).get("notional")),
        )

    def floor(self, quantity: Decimal) -> Decimal:
        """按数量步长向下取整。"""
        if self.step <= 0:
            return quantity
        return (quantity / self.step).to_integral_value(rounding=ROUND_DOWN) * self.step


class BinanceFutures:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        api_secret: str = "",
        session: Optional[requests.Session] = None,
        recv_window: int = 5000,
        timeout: Tuple[float, float] = (3.05, 8.0),
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        self.session = session or requests.Session()
        self.recv_window = recv_window
        self.timeout = timeout
        self._time_offset_ms = 0
        self._symbols: Optional[Dict[str, SymbolSpec]] = None

    @property
    def has_keys(self) -> bool:
        return bool(self.api_key and self.api_secret)

    # ---- HTTP

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = False,
        timeout: Optional[Tuple[float, float]] = None,
    ) -> Any:
        params = dict(params or {})
        headers = {}
        if signed:
            if not self.has_keys:
                raise BinanceError("没有配置币安 API 密钥（BINANCE_API_KEY / BINANCE_API_SECRET）")
            params["recvWindow"] = self.recv_window
            params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            query = urlencode(params)
            signature = hmac.new(self.api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
            query += "&signature=" + signature
            headers["X-MBX-APIKEY"] = self.api_key
        else:
            query = urlencode(params)
        url = self.base_url + path + ("?" + query if query else "")
        try:
            resp = self.session.request(method, url, headers=headers, timeout=timeout or self.timeout)
        except requests.RequestException as exc:
            # 只报异常类型：完整信息里带着含签名的 URL，不应该进日志
            raise BinanceUnknown("连接币安失败: %s" % type(exc).__name__) from exc
        return self._parse(resp)

    @staticmethod
    def _parse(resp: requests.Response) -> Any:
        try:
            data = resp.json()
        except ValueError:
            data = None
        if 200 <= resp.status_code < 300 and data is not None:
            return data
        code = data.get("code") if isinstance(data, dict) else None
        msg = data.get("msg") if isinstance(data, dict) else (resp.text or "").strip()[:160]
        if resp.status_code == 451:
            raise BinanceError(
                "币安拒绝了当前 IP 所在的地区（HTTP 451）。请把程序放到币安允许的地区运行，或在 settings.proxy 里配置代理",
                status=451, code=code,
            )
        text = "币安返回 HTTP %d" % resp.status_code
        if code is not None:
            text += "，错误码 %s" % code
        if msg:
            text += ": %s" % msg
        if resp.status_code >= 500 or data is None:
            raise BinanceUnknown(text, status=resp.status_code, code=code)
        raise BinanceError(text, status=resp.status_code, code=code)

    # ---- 公开接口

    def sync_time(self, timeout: Optional[Tuple[float, float]] = None) -> int:
        """校准本机与币安服务器的时间差（毫秒），签名请求要用。"""
        before = time.time()
        server = int(self._request("GET", "/fapi/v1/time", timeout=timeout)["serverTime"])
        after = time.time()
        self._time_offset_ms = server - int((before + after) / 2 * 1000)
        return self._time_offset_ms

    def symbols(self, refresh: bool = False) -> Dict[str, SymbolSpec]:
        if self._symbols is None or refresh:
            data = self._request("GET", "/fapi/v1/exchangeInfo")
            specs = {}
            for raw in data.get("symbols", []) if isinstance(data, dict) else []:
                if isinstance(raw, dict) and raw.get("symbol"):
                    specs[str(raw["symbol"])] = SymbolSpec.from_api(raw)
            if not specs:
                raise BinanceError("币安 exchangeInfo 返回里没有任何合约")
            self._symbols = specs
        return self._symbols

    def price(self, symbol: str) -> Decimal:
        data = self._request("GET", "/fapi/v1/ticker/price", {"symbol": symbol})
        price = _dec(data.get("price") if isinstance(data, dict) else None)
        if price <= 0:
            raise BinanceError("币安返回的 %s 价格无效" % symbol)
        return price

    # ---- 需要密钥的接口

    def hedge_mode(self) -> bool:
        """True = 双向持仓（对冲模式），False = 单向持仓。"""
        data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        value = data.get("dualSidePosition") if isinstance(data, dict) else False
        return value is True or str(value).lower() == "true"

    def available_usdt(self) -> Optional[Decimal]:
        data = self._request("GET", "/fapi/v3/balance", signed=True)
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and item.get("asset") == "USDT":
                return _dec(item.get("availableBalance"))
        return None

    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": leverage}, signed=True)

    def set_margin_type(self, symbol: str, margin_type: str) -> None:
        try:
            self._request("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": margin_type}, signed=True)
        except BinanceError as exc:
            if exc.code != _ERR_SAME_MARGIN_TYPE:
                raise

    def market_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        position_side: Optional[str] = None,
        client_order_id: Optional[str] = None,
        test: bool = False,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": _plain(quantity),
            "newOrderRespType": "RESULT",
        }
        if position_side:
            params["positionSide"] = position_side
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        path = "/fapi/v1/order/test" if test else "/fapi/v1/order"
        data = self._request("POST", path, params, signed=True)
        return data if isinstance(data, dict) else {}

    def get_order(self, symbol: str, client_order_id: str) -> Dict[str, Any]:
        data = self._request(
            "GET", "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_order_id}, signed=True
        )
        return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- 下单


@dataclass
class OrderResult:
    symbol: str
    side: str  # short / long
    ok: bool = False
    dry_run: bool = False
    quantity: str = ""
    ref_price: str = ""  # 换算数量时参考的价格
    order_id: str = ""
    client_order_id: str = ""
    status: str = ""
    executed_qty: str = ""
    avg_price: str = ""
    error: str = ""
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in ("", [], None)}


class Trader:
    """把配置里的下单设置落到币安上。dry_run=True 时只算不下。"""

    MAX_SECONDS = 15.0  # 一笔单最多折腾这么久，超过就放弃：过期的信号不值得再追

    def __init__(
        self,
        client: BinanceFutures,
        dry_run: bool,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.dry_run = dry_run
        self._sleep = sleep
        self._clock = clock
        self.specs: Dict[str, SymbolSpec] = {}
        self.hedge: Optional[bool] = None
        self.market_data_ok = False
        self._seq = 0

    # ---- 启动前检查

    def preflight(self, orders: List[OrderSpec], apply: bool) -> List[str]:
        """检查合约、密钥、数量是否可行。apply=True 时顺便把杠杆/保证金模式设好。

        返回提示信息列表；实盘模式下任何会导致下不了单的问题都直接抛 BinanceError。
        """
        notes: List[str] = []
        live = not self.dry_run
        try:
            all_specs = self.client.symbols()
            self.market_data_ok = True
        except BinanceError as exc:
            if live:
                raise
            notes.append("无法连接币安行情接口（%s）。模拟模式下继续运行，但无法估算下单数量" % exc)
            return notes

        for symbol in sorted({o.symbol for o in orders}):
            spec = all_specs.get(symbol)
            if spec is None:
                similar = [s for s in all_specs if symbol[:4] in s][:5]
                hint = "，相近的有: %s" % "、".join(similar) if similar else ""
                raise BinanceError("币安合约里没有 %s%s" % (symbol, hint))
            if spec.status != "TRADING":
                raise BinanceError("币安合约 %s 当前状态是 %s，不能交易" % (symbol, spec.status))
            self.specs[symbol] = spec

        for order in orders:
            spec = self.specs[order.symbol]
            try:
                price = self.client.price(order.symbol)
                quantity, order_notes = self._size(order, spec, price)
                notes.append(
                    "%s %s：现价 %s，预计下单数量 %s（约 %s USDT）"
                    % (order.side_cn, order.symbol, _plain(price), _plain(quantity), _plain((quantity * price).quantize(Decimal("0.01"))))
                )
                notes.extend(order_notes)
            except BinanceError as exc:
                if live:
                    raise
                notes.append("%s %s：%s" % (order.side_cn, order.symbol, exc))

        if not self.client.has_keys:
            if live:
                raise BinanceError("实盘模式需要币安 API 密钥：请在 .env 里填写 BINANCE_API_KEY 和 BINANCE_API_SECRET")
            notes.append("没有配置币安 API 密钥：模拟模式不需要，改成实盘前请填好")
            return notes

        try:
            self.client.sync_time()
            self.hedge = self.client.hedge_mode()
            notes.append("币安 API 密钥有效，持仓模式: %s" % ("双向（对冲）" if self.hedge else "单向"))
            available = self.client.available_usdt()
            if available is not None:
                notes.append("合约账户可用余额: %s USDT" % _plain(available.quantize(Decimal("0.01"))))
                for order in orders:
                    if order.usdt is not None and order.usdt / Decimal(order.leverage or 1) > available:
                        notes.append(
                            "注意：%s %s 需要保证金约 %s USDT，超过了可用余额"
                            % (order.side_cn, order.symbol, _plain((order.usdt / Decimal(order.leverage or 1)).quantize(Decimal("0.01"))))
                        )
        except BinanceError as exc:
            if live:
                raise BinanceError("币安 API 密钥检查失败: %s" % exc, status=exc.status, code=exc.code)
            notes.append("币安 API 密钥检查失败: %s" % exc)
            return notes

        if apply and live:
            done = set()
            for order in orders:
                if order.margin_type and (order.symbol, "m") not in done:
                    self.client.set_margin_type(order.symbol, order.margin_type)
                    done.add((order.symbol, "m"))
                    notes.append("%s 保证金模式已设为 %s" % (order.symbol, "逐仓" if order.margin_type == "ISOLATED" else "全仓"))
                if order.leverage and (order.symbol, "l") not in done:
                    self.client.set_leverage(order.symbol, order.leverage)
                    done.add((order.symbol, "l"))
                    notes.append("%s 杠杆已设为 %dx" % (order.symbol, order.leverage))
        return notes

    def keepalive(self) -> Optional[str]:
        """监控期间定期调用：让到币安的连接保持可用、时钟保持校准，这样触发那一刻不用现连现校。

        顺便起到"提前发现币安连不上"的作用。一切正常返回 None，否则返回问题描述。
        """
        try:
            self.client.sync_time(timeout=(2.0, 3.0))  # 超时设短一些，免得拖慢行情轮询
        except BinanceError as exc:
            return str(exc)
        return None

    # ---- 数量换算

    @staticmethod
    def _size(order: OrderSpec, spec: SymbolSpec, price: Optional[Decimal]) -> Tuple[Decimal, List[str]]:
        """算出实际下单数量。price 只有按金额下单（usdt）时必需；给了就顺便检查最小名义价值。"""
        notes: List[str] = []
        if order.quantity is not None:
            raw = order.quantity
        elif price is not None:
            raw = order.usdt / price  # type: ignore[operator]
        else:
            raise BinanceError("%s 按金额下单需要先拿到现价" % order.symbol)
        quantity = spec.floor(raw)
        if spec.max_qty > 0 and quantity > spec.max_qty:
            notes.append("%s 数量 %s 超过单笔市价单上限 %s，将按上限下单" % (order.symbol, _plain(quantity), _plain(spec.max_qty)))
            quantity = spec.floor(spec.max_qty)
        if quantity <= 0 or quantity < spec.min_qty:
            raise BinanceError(
                "%s 下单数量 %s 小于最小下单量 %s，请调大 usdt / quantity" % (order.symbol, _plain(quantity), _plain(spec.min_qty))
            )
        if price is not None and spec.min_notional > 0 and quantity * price < spec.min_notional:
            raise BinanceError(
                "%s 下单金额约 %s USDT，小于最小名义价值 %s USDT，请调大 usdt / quantity"
                % (order.symbol, _plain((quantity * price).quantize(Decimal("0.01"))), _plain(spec.min_notional))
            )
        return quantity, notes

    def _client_order_id(self) -> str:
        self._seq += 1
        return "pt-%d-%d" % (int(time.time() * 1000), self._seq)

    # ---- 执行

    def execute(self, order: OrderSpec, test: bool = False) -> OrderResult:
        """执行一笔下单设置。任何失败都体现在返回值的 ok / error 里，不向外抛异常。"""
        result = OrderResult(symbol=order.symbol, side=order.side, dry_run=self.dry_run and not test)
        try:
            self._execute(order, result, test)
        except BinanceError as exc:
            result.ok = False
            result.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - 下单路径上不能让意外异常打断主循环
            log.exception("下单时出现意外错误")
            result.ok = False
            result.error = "意外错误: %s" % type(exc).__name__
        return result

    def _execute(self, order: OrderSpec, result: OrderResult, test: bool) -> None:
        deadline = self._clock() + self.MAX_SECONDS
        spec = self.specs.get(order.symbol)
        if spec is None:
            if not self.dry_run or test:
                spec = self._with_retry(lambda: self.client.symbols(refresh=True), deadline).get(order.symbol)
            if spec is None:
                if self.dry_run and not test:
                    result.ok = True
                    result.notes.append("没有币安行情，无法估算数量")
                    return
                raise BinanceError("币安合约里没有 %s" % order.symbol)
            self.specs[order.symbol] = spec

        # 按币数下单不需要现价，省掉一次请求；按金额下单要用现价换算数量
        price = None
        if order.quantity is None:
            price = self._with_retry(lambda: self.client.price(order.symbol), deadline)
            result.ref_price = _plain(price)
        quantity, notes = self._size(order, spec, price)
        result.notes.extend(notes)
        result.quantity = _plain(quantity)

        if self.dry_run and not test:
            result.ok = True
            return

        side = "SELL" if order.side == "short" else "BUY"
        if self.hedge is None:
            self.hedge = self._with_retry(self.client.hedge_mode, deadline)
        cid = self._client_order_id()
        result.client_order_id = cid
        response = self._place(order, side, quantity, cid, deadline, test)
        result.ok = True
        result.order_id = str(response.get("orderId") or "")
        result.status = str(response.get("status") or ("TEST_OK" if test else ""))
        executed = _dec(response.get("executedQty"))
        result.executed_qty = _plain(executed) if response.get("executedQty") is not None else ""
        avg = _dec(response.get("avgPrice"))
        if avg <= 0 and executed > 0:
            avg = _dec(response.get("cumQuote")) / executed
        if avg > 0:
            result.avg_price = _plain(avg)

    def _with_retry(self, call: Callable[[], Any], deadline: float) -> Any:
        """只用于幂等的查询类请求：连接失败 / 5xx 时短暂重试。"""
        attempt = 0
        while True:
            try:
                return call()
            except BinanceUnknown:
                attempt += 1
                if attempt >= 3 or self._clock() >= deadline:
                    raise
                self._sleep(0.3)

    def _place(self, order: OrderSpec, side: str, quantity: Decimal, cid: str, deadline: float, test: bool) -> Dict[str, Any]:
        fixed_time = fixed_mode = False
        resends = 0
        while True:
            position_side = ("SHORT" if order.side == "short" else "LONG") if self.hedge else None
            try:
                return self.client.market_order(order.symbol, side, quantity, position_side, cid, test=test)
            except BinanceUnknown as exc:
                if test:
                    raise
                # 不知道订单有没有进去：先按自定义订单号查，查不到才重发，避免重复开仓
                found = self._lookup(order.symbol, cid, deadline)
                if found is not None:
                    return found
                resends += 1
                if resends > 2 or self._clock() >= deadline:
                    raise BinanceUnknown("%s（已确认订单未成交，放弃重试）" % exc, status=exc.status, code=exc.code)
                log.warning("下单请求没有得到回应，且查不到这笔订单，重新发送（第 %d 次）", resends)
            except BinanceError as exc:
                if exc.code == _ERR_TIMESTAMP and not fixed_time:
                    fixed_time = True
                    self.client.sync_time()
                elif exc.code == _ERR_POSITION_SIDE and not fixed_mode:
                    fixed_mode = True
                    self.hedge = self.client.hedge_mode()
                else:
                    raise

    def _lookup(self, symbol: str, cid: str, deadline: float) -> Optional[Dict[str, Any]]:
        """查这笔自定义订单号是否已在币安。返回订单；确认不存在返回 None；查不清楚则抛 BinanceUnknown。

        刚发出的订单可能要过一小会儿才查得到，所以要连续两次（间隔 1 秒）都查不到才算"不存在"。
        """
        last: Optional[BinanceError] = None
        missing = 0
        for attempt in range(5):
            if attempt:
                self._sleep(1.0)
            try:
                return self.client.get_order(symbol, cid)
            except BinanceUnknown as exc:
                last = exc
            except BinanceError as exc:
                if exc.code != _ERR_NO_ORDER:
                    raise
                missing += 1
                if missing >= 2:
                    return None
            if self._clock() >= deadline:
                break
        raise BinanceUnknown("下单结果未知，且无法向币安查询确认，请立即到币安检查持仓（%s）" % (last or "查询超时"))
