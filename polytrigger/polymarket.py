"""Polymarket 行情：把配置里的链接解析成具体市场，并拉取实时盘口。

只用公开只读接口，不需要任何密钥：
  - Gamma API：事件 / 市场的资料（标题、是否已关闭、每个结果对应的 token id）
  - CLOB API ：实时盘口、最新成交价、分钟级历史价格
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests

# Polymarket 网页显示概率的规则：买一卖一价差不超过 10 美分时取中间价，否则取最新成交价
DISPLAY_MAX_SPREAD = 0.10
_EPS = 1e-9
_BATCH = 100


class PolymarketError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


def make_session(proxy: str = "") -> requests.Session:
    """建立 HTTP 会话。proxy 留空时 requests 会自动使用环境变量 HTTPS_PROXY。"""
    session = requests.Session()
    session.headers["User-Agent"] = "polytrigger/0.1"
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    return session


# --------------------------------------------------------------------------- 市场资料


@dataclass(frozen=True)
class Market:
    id: str
    question: str
    title: str  # 子市场的短标题，例如 "December 31, 2026"；没有就用问题全文
    slug: str
    event_slug: str
    outcomes: Tuple[str, ...]
    token_ids: Tuple[str, ...]
    is_open: bool

    def token_for(self, outcome: str) -> str:
        want = outcome.strip().lower()
        for name, token in zip(self.outcomes, self.token_ids):
            if name.strip().lower() == want:
                return token
        raise PolymarketError(
            "市场「%s」没有名为 %r 的结果，可选: %s" % (self.title, outcome, " / ".join(self.outcomes))
        )


def _json_list(value: Any) -> List[Any]:
    """Gamma 把 outcomes / clobTokenIds 存成 JSON 字符串，这里统一还原成列表。"""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def market_from_gamma(raw: Dict[str, Any], event_slug: str = "") -> Market:
    outcomes = tuple(str(x) for x in _json_list(raw.get("outcomes")))
    tokens = tuple(str(x) for x in _json_list(raw.get("clobTokenIds")))
    question = str(raw.get("question") or "")
    is_open = (
        bool(outcomes)
        and len(outcomes) == len(tokens)
        and raw.get("active", True) is not False
        and not raw.get("closed")
        and not raw.get("archived")
        and raw.get("acceptingOrders", True) is not False
        and raw.get("enableOrderBook", True) is not False
    )
    if not event_slug:
        events = raw.get("events")
        if isinstance(events, list) and events and isinstance(events[0], dict):
            event_slug = str(events[0].get("slug") or "")
    return Market(
        id=str(raw.get("id") or ""),
        question=question,
        title=str(raw.get("groupItemTitle") or "").strip() or question,
        slug=str(raw.get("slug") or ""),
        event_slug=event_slug,
        outcomes=outcomes,
        token_ids=tokens,
        is_open=is_open,
    )


def parse_market_ref(ref: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """把配置里的 url 拆成 (事件 slug, 市场 slug, 裸 slug)。

    支持：
      https://polymarket.com/zh/event/<事件>            -> (事件, None, None)
      https://polymarket.com/event/<事件>/<市场>        -> (事件, 市场, None)
      https://polymarket.com/market/<市场>              -> (None, 市场, None)
      <slug>                                            -> (None, None, slug)  先当事件查，查不到再当市场查
    """
    ref = ref.strip()
    if "://" not in ref and not ref.lower().startswith(("polymarket.com", "www.polymarket.com")):
        slug = ref.strip("/")
        if not slug or "/" in slug or " " in slug:
            raise PolymarketError("看不懂的市场地址: %r（请填 Polymarket 的事件链接）" % ref)
        return None, None, slug
    parsed = urlparse(ref if "://" in ref else "https://" + ref)
    segments = [s for s in parsed.path.split("/") if s]
    if "event" in segments:
        rest = segments[segments.index("event") + 1:]
        if rest:
            return rest[0], (rest[1] if len(rest) > 1 else None), None
    elif "market" in segments:
        rest = segments[segments.index("market") + 1:]
        if rest:
            return None, rest[0], None
    raise PolymarketError("看不懂的市场地址: %r（应类似 https://polymarket.com/event/xxx）" % ref)


def select_markets(
    markets: Sequence[Market], patterns: Sequence[str], source: str
) -> Tuple[List[Market], List[Market]]:
    """按 match 里的关键字从一个事件的子市场里挑选，返回 (仍在交易的, 已关闭而被跳过的)。

    每个关键字先按标题/问题/slug 完全相同来找，找不到再按"包含"来找，且必须只对应一个
    仍在交易的市场：写错了（一个都对不上）或写得太含糊（对上好几个）都直接报错。
    对上的市场如果已经关闭/结算，则跳过并交给调用方提示——这样某个到期日过了之后，
    不用改配置也能继续监控其余的市场。
    """
    open_markets = [m for m in markets if m.is_open]
    available = "、".join("「%s」" % m.title for m in open_markets) or "（无）"
    if not patterns:
        return open_markets, []

    chosen: List[Market] = []
    skipped: List[Market] = []
    for pattern in patterns:
        want = pattern.strip().lower()
        exact = [m for m in markets if want in (m.title.lower(), m.question.lower(), m.slug.lower())]
        found = exact or [m for m in markets if want in m.title.lower() or want in m.question.lower()]
        live = [m for m in found if m.is_open]
        if len(live) == 1:
            if live[0] not in chosen:
                chosen.append(live[0])
        elif len(live) > 1:
            raise PolymarketError(
                "%s: 关键字 %r 匹配到多个市场（%s），请写得更具体"
                % (source, pattern, "、".join("「%s」" % m.title for m in live))
            )
        elif len(found) == 1:
            if found[0] not in skipped:
                skipped.append(found[0])
        elif found:
            raise PolymarketError(
                "%s: 关键字 %r 匹配到多个已关闭的市场（%s），请写得更具体"
                % (source, pattern, "、".join("「%s」" % m.title for m in found))
            )
        else:
            raise PolymarketError("%s: 找不到匹配 %r 的市场。仍在交易的有: %s" % (source, pattern, available))
    return chosen, skipped


# --------------------------------------------------------------------------- 盘口


@dataclass
class Book:
    token_id: str
    bids: List[Tuple[float, float]]  # (价格, 数量)，价格从高到低
    asks: List[Tuple[float, float]]  # (价格, 数量)，价格从低到高
    ts_ms: int = 0

    @classmethod
    def from_api(cls, raw: Any) -> Optional["Book"]:
        if not isinstance(raw, dict) or not raw.get("asset_id"):
            return None

        def levels(items: Any) -> List[Tuple[float, float]]:
            out = []
            for item in items if isinstance(items, list) else []:
                try:
                    price, size = float(item["price"]), float(item["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                if size > 0 and 0 < price < 1:
                    out.append((price, size))
            return out

        try:
            ts_ms = int(raw.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts_ms = 0
        return cls(
            token_id=str(raw["asset_id"]),
            bids=sorted(levels(raw.get("bids")), reverse=True),
            asks=sorted(levels(raw.get("asks"))),
            ts_ms=ts_ms,
        )

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0][0] if self.asks else None

    @staticmethod
    def _firm(levels: List[Tuple[float, float]], min_usd: float) -> Optional[float]:
        """从最优价往里累加挂单金额，返回累计金额达到 min_usd 的那一档价格。"""
        if not levels:
            return None
        if min_usd <= 0:
            return levels[0][0]
        total = 0.0
        for price, size in levels:
            total += price * size
            if total >= min_usd - _EPS:
                return price
        return None

    def firm_bid(self, min_usd: float) -> Optional[float]:
        return self._firm(self.bids, min_usd)

    def firm_ask(self, min_usd: float) -> Optional[float]:
        return self._firm(self.asks, min_usd)


@dataclass
class Quote:
    """某个结果（例如 Yes）此刻的报价。价格都是 0~1 的概率。"""

    bid: Optional[float]  # 买一
    ask: Optional[float]  # 卖一
    firm_bid: Optional[float]  # 有足够挂单金额支撑的买价（过滤掉几块钱的零星挂单）
    firm_ask: Optional[float]
    last: Optional[float] = None  # 最新成交价

    @property
    def spread(self) -> Optional[float]:
        if self.bid is None or self.ask is None:
            return None
        return self.ask - self.bid

    @property
    def tight(self) -> bool:
        spread = self.spread
        return spread is not None and spread <= DISPLAY_MAX_SPREAD + _EPS

    @property
    def display(self) -> Optional[float]:
        """Polymarket 网页上显示的概率：价差 ≤ 10 美分取中间价，否则取最新成交价。"""
        if self.tight:
            return (self.bid + self.ask) / 2.0  # type: ignore[operator]
        return self.last


def make_quote(book: Book, last: Optional[float], min_depth_usd: float) -> Quote:
    return Quote(
        bid=book.best_bid,
        ask=book.best_ask,
        firm_bid=book.firm_bid(min_depth_usd),
        firm_ask=book.firm_ask(min_depth_usd),
        last=last,
    )


def needs_last_trade(book: Book) -> bool:
    """价差太大或单边没有挂单时，显示概率要看最新成交价，才需要额外请求一次。"""
    bid, ask = book.best_bid, book.best_ask
    return bid is None or ask is None or (ask - bid) > DISPLAY_MAX_SPREAD + _EPS


# --------------------------------------------------------------------------- 接口客户端


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class PolymarketClient:
    def __init__(
        self,
        session: Optional[requests.Session] = None,
        gamma_url: str = "https://gamma-api.polymarket.com",
        clob_url: str = "https://clob.polymarket.com",
        timeout: Tuple[float, float] = (3.05, 6.0),
    ) -> None:
        self.session = session or make_session()
        self.gamma_url = gamma_url.rstrip("/")
        self.clob_url = clob_url.rstrip("/")
        self.timeout = timeout

    # ---- HTTP

    def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        try:
            resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
        except requests.RequestException as exc:
            raise PolymarketError("连接 Polymarket 失败: %s" % type(exc).__name__) from exc
        if resp.status_code != 200:
            body = (resp.text or "").strip().replace("\n", " ")[:160]
            raise PolymarketError("Polymarket 返回 HTTP %d: %s" % (resp.status_code, body), status=resp.status_code)
        try:
            return resp.json()
        except ValueError as exc:
            raise PolymarketError("Polymarket 返回的不是 JSON") from exc

    # ---- 市场资料（Gamma）

    def event_markets(self, slug: str) -> List[Market]:
        """一个事件下的全部子市场；事件不存在时返回空列表。"""
        data = self._request("GET", self.gamma_url + "/events", params={"slug": slug})
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return []
        raw_markets = data[0].get("markets")
        return [market_from_gamma(m, slug) for m in raw_markets if isinstance(m, dict)] if isinstance(raw_markets, list) else []

    def market_by_slug(self, slug: str) -> Optional[Market]:
        data = self._request("GET", self.gamma_url + "/markets", params={"slug": slug})
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return None
        return market_from_gamma(data[0])

    def resolve(self, url: str, patterns: Sequence[str]) -> Tuple[List[Market], List[Market]]:
        """把配置里的一条 markets 设置解析成具体市场，返回 (仍在交易的, 已关闭而被跳过的)。"""
        event_slug, market_slug, bare = parse_market_ref(url)
        if bare:
            markets = self.event_markets(bare)
            if markets:
                return select_markets(markets, patterns, "事件 %s" % bare)
            market_slug = bare
        if event_slug:
            markets = self.event_markets(event_slug)
            if not markets:
                raise PolymarketError("在 Polymarket 上找不到事件 %r，请检查链接" % event_slug)
            if not market_slug:
                return select_markets(markets, patterns, "事件 %s" % event_slug)
            hits = [m for m in markets if m.slug == market_slug]
            if not hits:
                raise PolymarketError("事件 %s 下找不到市场 %r" % (event_slug, market_slug))
            market = hits[0]
        else:
            found = self.market_by_slug(market_slug or "")
            if found is None:
                raise PolymarketError("在 Polymarket 上找不到 %r，请检查链接" % market_slug)
            market = found
        return ([market], []) if market.is_open else ([], [market])

    # ---- 行情（CLOB）

    def books(self, token_ids: Sequence[str]) -> Dict[str, Book]:
        """批量取盘口。已关闭或不存在的 token 不会出现在返回结果里。"""
        out: Dict[str, Book] = {}
        for chunk in _chunks(list(token_ids), _BATCH):
            data = self._request("POST", self.clob_url + "/books", json=[{"token_id": t} for t in chunk])
            if not isinstance(data, list):
                raise PolymarketError("盘口接口返回格式异常")
            for raw in data:
                book = Book.from_api(raw)
                if book is not None:
                    out[book.token_id] = book
        return out

    def last_trades(self, token_ids: Sequence[str]) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for chunk in _chunks(list(token_ids), _BATCH):
            data = self._request("POST", self.clob_url + "/last-trades-prices", json=[{"token_id": t} for t in chunk])
            if not isinstance(data, list):
                raise PolymarketError("最新成交价接口返回格式异常")
            for raw in data:
                try:
                    price = float(raw["price"])
                    token = str(raw["token_id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 < price < 1:
                    out[token] = price
        return out

    def price_history(self, token_id: str, start_ts: float, end_ts: float) -> List[Tuple[float, float]]:
        """分钟级历史价格 [(unix 时间, 价格), ...]，按时间升序。"""
        data = self._request(
            "GET",
            self.clob_url + "/prices-history",
            params={"market": token_id, "startTs": int(start_ts), "endTs": int(end_ts), "fidelity": 1},
        )
        history = data.get("history") if isinstance(data, dict) else None
        points: List[Tuple[float, float]] = []
        for item in history if isinstance(history, list) else []:
            try:
                ts, price = float(item["t"]), float(item["p"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= price <= 1:
                points.append((ts, price))
        points.sort()
        return points
