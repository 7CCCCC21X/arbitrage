"""读取并校验 config.yaml。

校验故意做得很严：拼错的配置项、缺失的字段、不合理的数值都会在启动时直接报错，
而不是悄悄套用默认值——这是会真实下单的程序，宁可启动不了也不要带着错误配置运行。
"""
from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import yaml


class ConfigError(Exception):
    """配置有问题。错误信息里带有出错的位置，例如 rules[0].trigger.points。"""


# --------------------------------------------------------------------------- 数据结构


@dataclass
class Settings:
    dry_run: bool = True
    poll_interval: float = 1.0
    proxy: str = ""
    state_file: str = "state.json"
    log_file: str = "logs/bot.log"
    heartbeat_seconds: float = 60.0
    refresh_seconds: float = 300.0
    max_data_gap_seconds: float = 30.0  # 行情中断超过这么久，确认中的信号作废、重新确认


@dataclass
class PolymarketSettings:
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"


@dataclass
class BinanceSettings:
    testnet: bool = False
    base_url: str = ""
    recv_window: int = 5000

    @property
    def url(self) -> str:
        if self.base_url:
            return self.base_url.rstrip("/")
        return "https://demo-fapi.binance.com" if self.testnet else "https://fapi.binance.com"


@dataclass
class MarketSpec:
    url: str
    match: List[str] = field(default_factory=list)
    outcome: str = "Yes"


@dataclass
class TriggerSpec:
    direction: str = "up"  # up / down
    points: float = 20.0  # 单位：点（1 点 = 1% 概率）
    window_seconds: float = 300.0
    confirm_seconds: float = 2.0
    price_mode: str = "strict"  # strict / display
    normal_seconds: float = 3600.0
    normal_points: float = 10.0
    min_depth_usd: float = 50.0

    @property
    def threshold(self) -> float:
        """触发幅度，换算成概率（20 点 -> 0.20）。"""
        return self.points / 100.0

    @property
    def normal_threshold(self) -> float:
        return self.normal_points / 100.0


@dataclass
class OrderSpec:
    symbol: str
    side: str  # short / long
    usdt: Optional[Decimal] = None
    quantity: Optional[Decimal] = None
    leverage: Optional[int] = None
    margin_type: Optional[str] = None  # ISOLATED / CROSSED

    @property
    def side_cn(self) -> str:
        return "做空" if self.side == "short" else "做多"

    @property
    def size_text(self) -> str:
        if self.usdt is not None:
            return "名义 %s USDT" % _plain(self.usdt)
        return "数量 %s" % _plain(self.quantity)


@dataclass
class RuleSpec:
    name: str
    markets: List[MarketSpec]
    trigger: TriggerSpec
    orders: List[OrderSpec]
    enabled: bool = True
    max_triggers: int = 1
    cooldown_seconds: float = 3600.0


@dataclass
class Config:
    settings: Settings
    polymarket: PolymarketSettings
    binance: BinanceSettings
    rules: List[RuleSpec]
    path: str = ""

    @property
    def active_rules(self) -> List[RuleSpec]:
        return [r for r in self.rules if r.enabled]


# --------------------------------------------------------------------------- 校验工具

_DIRECTIONS = {
    "up": "up", "rise": "up", "涨": "up", "上涨": "up",
    "down": "down", "fall": "down", "跌": "down", "下跌": "down",
}
_SIDES = {
    "short": "short", "sell": "short", "空": "short", "做空": "short",
    "long": "long", "buy": "long", "多": "long", "做多": "long",
}
_MARGIN_TYPES = {
    "isolated": "ISOLATED", "逐仓": "ISOLATED",
    "crossed": "CROSSED", "cross": "CROSSED", "全仓": "CROSSED",
}
_PRICE_MODES = {"strict", "display"}
_RULE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_SYMBOL = re.compile(r"^[A-Z0-9]{3,30}$")


def _plain(d: Optional[Decimal]) -> str:
    """Decimal 转成不带科学计数法、不带多余 0 的字符串。"""
    if d is None:
        return ""
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


class _Node:
    """包一层 dict：记录读取过哪些键，最后检查有没有多余（多半是拼错）的键。"""

    def __init__(self, data: Any, where: str) -> None:
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ConfigError("%s: 这里应该是一组 `名称: 值`" % (where or "配置文件"))
        self.data = data
        self.where = where
        self.used = set()

    def at(self, key: str) -> str:
        return "%s.%s" % (self.where, key) if self.where else key

    def has(self, key: str) -> bool:
        return self.data.get(key) is not None

    def get(self, key: str, default: Any = None) -> Any:
        self.used.add(key)
        value = self.data.get(key)
        return default if value is None else value

    def require(self, key: str) -> Any:
        self.used.add(key)
        if self.data.get(key) is None:
            # 多半不是漏填而是拼错了：把长得像的那个配置项指出来
            close = difflib.get_close_matches(key, [str(k) for k in self.data if k not in self.used], n=1)
            hint = "（这里有个 %s，是不是把 %s 拼错了？）" % (close[0], key) if close else ""
            raise ConfigError("%s: 必须填写%s" % (self.at(key), hint))
        return self.data[key]

    def done(self) -> None:
        extra = [str(k) for k in self.data if k not in self.used]
        if extra:
            raise ConfigError(
                "%s: 不认识的配置项 %s（是不是拼写错了？）" % (self.where or "配置文件", "、".join(extra))
            )


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s: 应该是数字，现在是 %r" % (where, value))
    return float(value)


def _integer(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s: 应该是整数，现在是 %r" % (where, value))
    return value


def _boolean(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError("%s: 应该是 true 或 false，现在是 %r" % (where, value))
    return value


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("%s: 应该是一段文字，现在是 %r" % (where, value))
    return value.strip()


def _decimal(value: Any, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ConfigError("%s: 应该是数字，现在是 %r" % (where, value))
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ConfigError("%s: 应该是数字，现在是 %r" % (where, value))
    if not d.is_finite() or d <= 0:
        raise ConfigError("%s: 必须大于 0" % where)
    return d


def _choice(value: Any, where: str, table: Dict[str, str]) -> str:
    key = str(value).strip().lower()
    if key not in table:
        raise ConfigError("%s: 不支持 %r，可选值: %s" % (where, value, " / ".join(sorted(set(table.values())))))
    return table[key]


def _outcome(value: Any, where: str) -> str:
    # YAML 会把不带引号的 Yes / No 解析成布尔值，这里还原回来
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    return _text(value, where)


def normalize_symbol(value: Any, where: str = "symbol") -> str:
    symbol = re.sub(r"[\s/_\-:]", "", str(value)).upper()
    if not _SYMBOL.match(symbol):
        raise ConfigError("%s: 合约代码格式不对: %r（应类似 PREDICTUSDT）" % (where, value))
    return symbol


# --------------------------------------------------------------------------- 各段解析


def _parse_settings(raw: Any) -> Settings:
    n = _Node(raw, "settings")
    s = Settings()
    s.dry_run = _boolean(n.get("dry_run", s.dry_run), n.at("dry_run"))
    s.poll_interval = _number(n.get("poll_interval", s.poll_interval), n.at("poll_interval"))
    if s.poll_interval < 0.2:
        raise ConfigError("settings.poll_interval: 不能小于 0.2 秒（太频繁会被 Polymarket 限流）")
    s.proxy = str(n.get("proxy", "") or "").strip()
    s.state_file = _text(n.get("state_file", s.state_file), n.at("state_file"))
    s.log_file = str(n.get("log_file", s.log_file) or "").strip()
    s.heartbeat_seconds = _number(n.get("heartbeat_seconds", s.heartbeat_seconds), n.at("heartbeat_seconds"))
    s.refresh_seconds = _number(n.get("refresh_seconds", s.refresh_seconds), n.at("refresh_seconds"))
    if s.refresh_seconds < 10:
        raise ConfigError("settings.refresh_seconds: 不能小于 10 秒")
    s.max_data_gap_seconds = _number(n.get("max_data_gap_seconds", s.max_data_gap_seconds), n.at("max_data_gap_seconds"))
    if s.max_data_gap_seconds < 3 * s.poll_interval:
        raise ConfigError("settings.max_data_gap_seconds: 至少要是 poll_interval 的 3 倍")
    n.done()
    return s


def _parse_polymarket(raw: Any) -> PolymarketSettings:
    n = _Node(raw, "polymarket")
    p = PolymarketSettings()
    p.gamma_url = _text(n.get("gamma_url", p.gamma_url), n.at("gamma_url")).rstrip("/")
    p.clob_url = _text(n.get("clob_url", p.clob_url), n.at("clob_url")).rstrip("/")
    n.done()
    return p


def _parse_binance(raw: Any) -> BinanceSettings:
    n = _Node(raw, "binance")
    b = BinanceSettings()
    b.testnet = _boolean(n.get("testnet", b.testnet), n.at("testnet"))
    b.base_url = str(n.get("base_url", "") or "").strip()
    b.recv_window = _integer(n.get("recv_window", b.recv_window), n.at("recv_window"))
    if not 1000 <= b.recv_window <= 60000:
        raise ConfigError("binance.recv_window: 应在 1000 ~ 60000 毫秒之间")
    for secret_key in ("api_key", "api_secret", "key", "secret"):
        if secret_key in n.data:
            raise ConfigError(
                "binance.%s: 不要把 API 密钥写进配置文件。请放到 .env 文件或环境变量 "
                "BINANCE_API_KEY / BINANCE_API_SECRET 里" % secret_key
            )
    n.done()
    return b


def _parse_market(raw: Any, where: str) -> MarketSpec:
    if isinstance(raw, str):  # 允许直接写一个链接
        raw = {"url": raw}
    n = _Node(raw, where)
    url = _text(n.require("url"), n.at("url"))
    match_raw = n.get("match", [])
    if isinstance(match_raw, (str, bool, int, float)):
        match_raw = [match_raw]
    if not isinstance(match_raw, list):
        raise ConfigError("%s: 应该是一个列表，例如 [\"December 31, 2026\"]" % n.at("match"))
    match = []
    for i, item in enumerate(match_raw):
        if isinstance(item, (dict, list)) or item is None:
            raise ConfigError("%s[%d]: 应该是一段文字" % (n.at("match"), i))
        match.append(_outcome(item, "%s[%d]" % (n.at("match"), i)))
    outcome = _outcome(n.get("outcome", "Yes"), n.at("outcome"))
    n.done()
    return MarketSpec(url=url, match=match, outcome=outcome)


def _parse_trigger(raw: Any, where: str) -> TriggerSpec:
    n = _Node(raw, where)
    t = TriggerSpec()
    t.direction = _choice(n.get("direction", t.direction), n.at("direction"), _DIRECTIONS)
    t.points = _number(n.require("points"), n.at("points"))
    if not 0 < t.points < 100:
        raise ConfigError("%s: 应在 0 ~ 100 之间（单位是点，20 表示概率变动 20 个百分点）" % n.at("points"))
    t.window_seconds = _number(n.get("window_seconds", t.window_seconds), n.at("window_seconds"))
    if t.window_seconds <= 0:
        raise ConfigError("%s: 必须大于 0" % n.at("window_seconds"))
    t.confirm_seconds = _number(n.get("confirm_seconds", t.confirm_seconds), n.at("confirm_seconds"))
    if t.confirm_seconds < 0 or t.confirm_seconds >= t.window_seconds:
        raise ConfigError("%s: 应大于等于 0 且小于 window_seconds" % n.at("confirm_seconds"))
    mode = str(n.get("price_mode", t.price_mode)).strip().lower()
    if mode not in _PRICE_MODES:
        raise ConfigError("%s: 不支持 %r，可选值: strict / display" % (n.at("price_mode"), mode))
    t.price_mode = mode
    t.normal_points = _number(n.get("normal_points", t.points / 2.0), n.at("normal_points"))
    if not 0 <= t.normal_points <= t.points:
        raise ConfigError("%s: 应在 0 ~ points 之间（0 表示关闭这项过滤）" % n.at("normal_points"))
    t.normal_seconds = _number(n.get("normal_seconds", max(t.normal_seconds, t.window_seconds)), n.at("normal_seconds"))
    if t.normal_seconds < t.window_seconds:
        raise ConfigError("%s: 不能小于 window_seconds" % n.at("normal_seconds"))
    t.min_depth_usd = _number(n.get("min_depth_usd", t.min_depth_usd), n.at("min_depth_usd"))
    if t.min_depth_usd < 0:
        raise ConfigError("%s: 不能是负数" % n.at("min_depth_usd"))
    n.done()
    return t


def _parse_order(raw: Any, where: str) -> OrderSpec:
    n = _Node(raw, where)
    symbol = normalize_symbol(n.require("symbol"), n.at("symbol"))
    side = _choice(n.require("side"), n.at("side"), _SIDES)
    usdt = _decimal(n.get("usdt"), n.at("usdt")) if n.has("usdt") else None
    quantity = _decimal(n.get("quantity"), n.at("quantity")) if n.has("quantity") else None
    n.used.update(("usdt", "quantity"))
    if (usdt is None) == (quantity is None):
        raise ConfigError("%s: usdt（按金额）和 quantity（按币数）必须填且只能填一个" % where)
    leverage = None
    if n.has("leverage"):
        leverage = _integer(n.get("leverage"), n.at("leverage"))
        if not 1 <= leverage <= 125:
            raise ConfigError("%s: 应在 1 ~ 125 之间" % n.at("leverage"))
    n.used.add("leverage")
    margin_type = None
    if n.has("margin_type"):
        margin_type = _choice(n.get("margin_type"), n.at("margin_type"), _MARGIN_TYPES)
    n.used.add("margin_type")
    n.done()
    return OrderSpec(symbol=symbol, side=side, usdt=usdt, quantity=quantity, leverage=leverage, margin_type=margin_type)


def _parse_rule(raw: Any, where: str) -> RuleSpec:
    n = _Node(raw, where)
    name = str(n.require("name")).strip()
    if not _RULE_NAME.match(name):
        raise ConfigError("%s: 规则名只能用字母、数字、- _ . ，最长 40 个字符，现在是 %r" % (n.at("name"), name))
    enabled = _boolean(n.get("enabled", True), n.at("enabled"))

    markets_raw = n.require("markets")
    if not isinstance(markets_raw, list) or not markets_raw:
        raise ConfigError("%s: 至少要有一个市场" % n.at("markets"))
    markets = [_parse_market(m, "%s[%d]" % (n.at("markets"), i)) for i, m in enumerate(markets_raw)]

    trigger = _parse_trigger(n.require("trigger"), n.at("trigger"))

    orders_raw = n.require("orders")
    if not isinstance(orders_raw, list) or not orders_raw:
        raise ConfigError("%s: 至少要有一笔下单设置" % n.at("orders"))
    orders = [_parse_order(o, "%s[%d]" % (n.at("orders"), i)) for i, o in enumerate(orders_raw)]

    max_triggers = _integer(n.get("max_triggers", 1), n.at("max_triggers"))
    if max_triggers < 1:
        raise ConfigError("%s: 至少为 1" % n.at("max_triggers"))
    cooldown = _number(n.get("cooldown_seconds", 3600.0), n.at("cooldown_seconds"))
    if cooldown < 0:
        raise ConfigError("%s: 不能是负数" % n.at("cooldown_seconds"))
    n.done()
    return RuleSpec(
        name=name, markets=markets, trigger=trigger, orders=orders,
        enabled=enabled, max_triggers=max_triggers, cooldown_seconds=cooldown,
    )


def _check_symbol_conflicts(rules: List[RuleSpec]) -> None:
    """同一个合约的杠杆/保证金模式是账户级设置，不同规则里写得不一样就无法同时满足。"""
    seen: Dict[str, Dict[str, Any]] = {}
    for rule in rules:
        if not rule.enabled:
            continue
        for order in rule.orders:
            slot = seen.setdefault(order.symbol, {})
            for attr, label in (("leverage", "杠杆"), ("margin_type", "保证金模式")):
                value = getattr(order, attr)
                if value is None:
                    continue
                if attr in slot and slot[attr][0] != value:
                    raise ConfigError(
                        "合约 %s 的%s设置冲突：规则 %s 里是 %s，规则 %s 里是 %s"
                        % (order.symbol, label, slot[attr][1], slot[attr][0], rule.name, value)
                    )
                slot[attr] = (value, rule.name)


# --------------------------------------------------------------------------- 入口


def parse_config(raw: Any, path: str = "") -> Config:
    root = _Node(raw, "")
    settings = _parse_settings(root.get("settings"))
    polymarket = _parse_polymarket(root.get("polymarket"))
    binance = _parse_binance(root.get("binance"))
    rules_raw = root.require("rules")
    if not isinstance(rules_raw, list) or not rules_raw:
        raise ConfigError("rules: 至少要有一条规则")
    rules = [_parse_rule(r, "rules[%d]" % i) for i, r in enumerate(rules_raw)]
    root.done()

    names = [r.name for r in rules]
    for name in names:
        if names.count(name) > 1:
            raise ConfigError("rules: 规则名 %r 重复了，每条规则的 name 必须唯一" % name)
    _check_symbol_conflicts(rules)

    base = os.path.dirname(os.path.abspath(path)) if path else os.getcwd()
    settings.state_file = os.path.join(base, settings.state_file)
    if settings.log_file:
        settings.log_file = os.path.join(base, settings.log_file)
    return Config(settings=settings, polymarket=polymarket, binance=binance, rules=rules, path=path)


def load_config(path: str) -> Config:
    if not os.path.exists(path):
        raise ConfigError("找不到配置文件 %s" % path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ConfigError("配置文件 %s 的 YAML 格式有误: %s" % (path, exc))
    if raw is None:
        raise ConfigError("配置文件 %s 是空的" % path)
    return parse_config(raw, path)


def load_env_file(path: str) -> bool:
    """读取 .env（KEY=VALUE，每行一个）。已存在的环境变量不会被覆盖。"""
    if not os.path.isfile(path):
        return False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    return True
