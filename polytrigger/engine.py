"""主循环：轮询 Polymarket 盘口 → 判断是否触发 → 在币安下单。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .binance import OrderResult, Trader
from .config import Config, RuleSpec, TriggerSpec
from .detector import Detector, Signal
from .polymarket import Market, PolymarketClient, PolymarketError, Quote, make_quote, needs_last_trade
from .state import StateStore

log = logging.getLogger("polytrigger")

_MISSING_BEFORE_REFRESH = 5  # 盘口连续缺失这么多次，就去确认市场是不是已经关闭
_MIN_REFRESH_GAP = 30.0
_MAX_BACKOFF = 5.0  # 行情接口出错时最多隔这么久再试：中断越久，错过行情的风险越大
_KEEPALIVE_SECONDS = 30.0  # 实盘模式下每隔这么久碰一下币安，保持连接和时钟就绪
_PATCH_HOLE_SECONDS = 120.0  # 某个市场的行情中断超过这么久，恢复时用历史价格把这段空白补上


class EngineError(Exception):
    """启动阶段发现没法运行（例如所有市场都已关闭）。"""


def pct(value: Optional[float]) -> str:
    return "--" if value is None else "%.1f%%" % (value * 100)


def pts(value: Optional[float]) -> str:
    return "--" if value is None else "%+.1f" % (value * 100)


@dataclass(eq=False)
class Watch:
    """一条规则盯着的一个市场结果（例如「December 31, 2026」的 Yes）。"""

    rule: "RuleRuntime"
    market: Market
    outcome: str
    token_id: str
    detector: Detector
    active: bool = True
    missing: int = 0
    quote: Optional[Quote] = None
    signal: Optional[Signal] = None
    seen_at: Optional[float] = None  # 上一次拿到报价的时刻

    @property
    def label(self) -> str:
        return "%s [%s]" % (self.market.title, self.outcome)


@dataclass(eq=False)
class RuleRuntime:
    spec: RuleSpec
    watches: List[Watch] = field(default_factory=list)

    @property
    def active_watches(self) -> List[Watch]:
        return [w for w in self.watches if w.active]


def current_price(quote: Quote, trigger: TriggerSpec) -> Optional[float]:
    """用哪个价格判断"现在涨/跌到哪了"。

    strict（默认）：上涨看买价、下跌看卖价，而且要有足够挂单金额支撑——必须有人真金白银
    挂单愿意按这个价成交才算数，薄盘口被一笔小单扫出来的成交价不算。
    display：直接用网页显示的概率，更灵敏但容易被小单带偏。
    """
    if trigger.price_mode == "display":
        return quote.display
    return quote.firm_bid if trigger.direction == "up" else quote.firm_ask


def trigger_line(trigger: TriggerSpec, signal: Signal) -> Optional[float]:
    """现价到达哪个位置会满足触发条件（同时考虑"突然"和"高于常态价"两个条件）。"""
    if signal.extreme is None:
        return None
    sign = 1.0 if trigger.direction == "up" else -1.0
    line = sign * signal.extreme + trigger.threshold
    if trigger.normal_threshold > 0 and signal.normal is not None:
        line = max(line, sign * signal.normal + trigger.normal_threshold)
    return sign * line


class Engine:
    def __init__(
        self,
        config: Config,
        pm: PolymarketClient,
        trader: Trader,
        state: StateStore,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.pm = pm
        self.trader = trader
        self.state = state
        self.clock = clock
        self.wall = wall
        self.sleep = sleep
        self.rules: List[RuleRuntime] = []
        self._stop = False
        self._fail_count = 0
        self._fail_since: Optional[float] = None
        self._last_heartbeat: Optional[float] = None
        self._last_refresh: Optional[float] = None
        self._last_keepalive: Optional[float] = None
        self._binance_down = False
        self._elapsed = 0.0
        self._tick: Optional[Tuple[float, float]] = None

    def now(self) -> float:
        """给行情观察打时间戳用的时钟：只增不减，并且把系统休眠的时间也算进去。

        time.monotonic() 在 Linux / macOS 上休眠期间是不走的：电脑合上盖子几小时再打开，
        它会以为只过了一瞬间，休眠期间慢慢发生的变化就会被当成"突然"。所以每一步取
        单调时钟和系统时间两者中走得多的那个（系统时间被往回拨时退回用单调时钟）。
        """
        mono, wall = self.clock(), self.wall()
        if self._tick is not None:
            self._elapsed += max(mono - self._tick[0], wall - self._tick[1], 0.0)
        self._tick = (mono, wall)
        return self._elapsed

    # ------------------------------------------------------------------ 启动

    def setup(self, apply: bool = True, backfill: bool = True) -> None:
        """解析市场、检查币安侧设置。apply=False 时保证不改动账户上的任何设置。"""
        self._resolve_markets(acknowledge=apply)
        orders = [o for rt in self.rules if not self.exhausted(rt) for o in rt.spec.orders]
        for note in self.trader.preflight(orders, apply=apply):
            log.info("币安: %s", note)
        if backfill:
            self._backfill()
        self._last_refresh = self._last_keepalive = self.clock()

    def _new_detector(self, trigger: TriggerSpec) -> Detector:
        return Detector(
            direction=trigger.direction,
            threshold=trigger.threshold,
            window=trigger.window_seconds,
            confirm=trigger.confirm_seconds,
            normal_window=trigger.normal_seconds,
            normal_threshold=trigger.normal_threshold,
            max_gap=self.config.settings.max_data_gap_seconds,
        )

    def _resolve_markets(self, acknowledge: bool = True) -> None:
        self.rules = []
        for spec in self.config.active_rules:
            rt = RuleRuntime(spec=spec)
            self.rules.append(rt)
            for entry in self.state.unfinished(spec.name):
                log.warning(
                    "规则 %s 在 %s 触发后，程序在下单途中退出，下单结果未知——请到币安确认持仓",
                    spec.name, entry.get("time", "上次"),
                )
                if acknowledge:
                    self.state.mark_unknown(entry)
            if self.exhausted(rt):
                log.info(
                    "规则 %s 已触发过 %d 次（上限 %d 次），不再监控。要重新启用请运行: python -m polytrigger reset %s",
                    spec.name, self.state.fired_count(spec.name), spec.max_triggers, spec.name,
                )
                continue
            seen = set()
            for market_spec in spec.markets:
                try:
                    markets, closed = self.pm.resolve(market_spec.url, market_spec.match)
                except PolymarketError as exc:
                    raise PolymarketError("规则 %s: %s" % (spec.name, exc), status=exc.status) from exc
                for market in closed:
                    log.warning("规则 %s: 市场「%s」已经关闭/结算，跳过", spec.name, market.title)
                for market in markets:
                    try:
                        token = market.token_for(market_spec.outcome)
                    except PolymarketError as exc:
                        raise PolymarketError("规则 %s: %s" % (spec.name, exc)) from exc
                    if token in seen:
                        continue
                    seen.add(token)
                    rt.watches.append(
                        Watch(rule=rt, market=market, outcome=market_spec.outcome, token_id=token,
                              detector=self._new_detector(spec.trigger))
                    )
            if not rt.watches:
                log.warning("规则 %s 没有仍在交易的市场可以监控", spec.name)
        if not self.rules:
            raise EngineError("配置里没有启用的规则（所有规则都是 enabled: false）")
        if not any(rt.watches for rt in self.rules):
            raise EngineError("没有可以监控的市场：规则要么已经触发过，要么对应的市场都已关闭")

    def _backfill(self) -> None:
        """用最近一段历史价格预热"常态价"，这样刚启动时也能识别"砸盘后拉回"的假信号。"""
        for rt in self.rules:
            for watch in rt.watches:
                self._load_history(watch, rt.spec.trigger.normal_seconds, "常态价改为从现在开始积累")

    def _load_history(self, watch: Watch, seconds: float, fallback: str) -> None:
        """把最近 seconds 秒的分钟级历史价格喂给"常态价"。失败只提示，不影响运行。"""
        trigger = watch.rule.spec.trigger
        if trigger.normal_points <= 0:
            return
        now, now_wall = self.now(), self.wall()
        try:
            history = self.pm.price_history(watch.token_id, now_wall - seconds, now_wall)
        except PolymarketError as exc:
            log.warning("[%s] %s 取历史价格失败（%s），%s", watch.rule.spec.name, watch.label, exc, fallback)
            return
        watch.detector.backfill(
            (now - (now_wall - ts), price) for ts, price in history if now_wall - seconds < ts <= now_wall
        )

    # ------------------------------------------------------------------ 规则状态

    def exhausted(self, rt: RuleRuntime) -> bool:
        return self.state.fired_count(rt.spec.name) >= rt.spec.max_triggers

    def in_cooldown(self, rt: RuleRuntime) -> bool:
        last = self.state.last_fired_at(rt.spec.name)
        return last is not None and self.wall() - last < rt.spec.cooldown_seconds

    def finished(self) -> bool:
        return all(self.exhausted(rt) or not rt.active_watches for rt in self.rules)

    def _live_watches(self) -> List[Watch]:
        return [w for rt in self.rules if not self.exhausted(rt) for w in rt.active_watches]

    # ------------------------------------------------------------------ 轮询

    def fetch_quotes(self) -> bool:
        """拉一次盘口并更新每个 Watch 的报价（不做触发判断）。失败返回 False。"""
        watches = self._live_watches()
        tokens = sorted({w.token_id for w in watches})
        if not tokens:
            return True
        try:
            books = self.pm.books(tokens)
        except PolymarketError as exc:
            self._poll_failed(exc)
            return False
        self._poll_ok()
        need_last = [t for t in tokens if t in books and needs_last_trade(books[t])]
        lasts: Dict[str, float] = {}
        if need_last:
            try:
                lasts = self.pm.last_trades(need_last)
            except PolymarketError as exc:
                log.debug("取最新成交价失败: %s", exc)
        for watch in watches:
            book = books.get(watch.token_id)
            if book is None:
                watch.missing += 1
                watch.quote = None
                continue
            watch.missing = 0
            watch.quote = make_quote(book, lasts.get(watch.token_id), watch.rule.spec.trigger.min_depth_usd)
        return True

    def poll_once(self) -> List[Dict[str, Any]]:
        """一轮完整的"取行情 → 判断 → 触发"。返回本轮触发的记录。"""
        now = self.now()
        if not self.fetch_quotes():
            return []
        fired: List[Watch] = []
        for watch in self._live_watches():
            quote = watch.quote
            if quote is None:
                continue
            if watch.seen_at is not None and now - watch.seen_at > _PATCH_HOLE_SECONDS:
                # 中断了很久：把这段时间的价格补上，免得常态价还停留在中断之前
                self._load_history(watch, now - watch.seen_at, "常态价暂时按中断前的价格估算")
            watch.seen_at = now
            trigger = watch.rule.spec.trigger
            signal = watch.detector.observe(now, current_price(quote, trigger), quote.display)
            watch.signal = signal
            self._log_signal(watch, signal)
            if signal.fired:
                fired.append(watch)

        events: List[Dict[str, Any]] = []
        handled = set()
        for watch in fired:
            rt = watch.rule
            if id(rt) in handled:
                continue
            handled.add(id(rt))
            signal = watch.signal
            for other in rt.watches:  # 同一段行情只算一次：以当前价位为新起点
                other.detector.reset()
            if self.in_cooldown(rt):
                log.info("[%s] %s 再次满足触发条件，但规则还在冷却期内，忽略", rt.spec.name, watch.label)
                continue
            events.append(self._fire(rt, watch, signal))
        return events

    def _log_signal(self, watch: Watch, signal: Signal) -> None:
        name, trigger = watch.rule.spec.name, watch.rule.spec.trigger
        word = "上涨" if trigger.direction == "up" else "下跌"
        if signal.gap:
            log.warning(
                "[%s] %s 行情中断了约 %.0f 秒（超过 %.0f 秒没再见到过的旧价格不再作为基准）",
                name, watch.label, signal.gap, trigger.window_seconds,
            )
        if signal.started and not signal.fired:
            log.info(
                "[%s] %s 现价 %s，较 %.0f 秒内的 %s %s %s 点，再持续 %.1f 秒就触发",
                name, watch.label, pct(signal.current), trigger.window_seconds, pct(signal.extreme), word,
                pts(signal.move).lstrip("+"), trigger.confirm_seconds,
            )
        elif signal.cancelled and not signal.started:
            log.info("[%s] %s 条件没能持续（现价 %s），取消本次信号", name, watch.label, pct(signal.current))

    # ------------------------------------------------------------------ 触发

    def _fire(self, rt: RuleRuntime, watch: Watch, signal: Signal) -> Dict[str, Any]:
        spec, trigger = rt.spec, rt.spec.trigger
        word = "上涨" if trigger.direction == "up" else "下跌"
        mode = "模拟" if self.trader.dry_run else "实盘"
        log.warning("=" * 72)
        log.warning("触发规则 %s（%s）", spec.name, mode)
        log.warning("  市场: %s  [%s]", watch.market.question, watch.outcome)
        log.warning(
            "  概率 %.0f 秒内从 %s %s到 %s（%s 点，阈值 %g 点）；常态价 %s",
            trigger.window_seconds, pct(signal.extreme), word, pct(signal.current),
            pts(signal.move).lstrip("+"), trigger.points, pct(signal.normal),
        )
        info = {
            "rule": spec.name,
            "mode": mode,
            "market": watch.market.question,
            "outcome": watch.outcome,
            "direction": trigger.direction,
            "price": signal.current,
            "from": signal.extreme,
            "normal": signal.normal,
            "move_points": round((signal.move or 0.0) * 100, 2),
        }
        # 先记下"已触发"再下单：就算下单途中崩溃，重启后也不会重复开仓
        entry = self.state.begin_fire(spec.name, info, now=self.wall())
        results: List[OrderResult] = []
        for order in spec.orders:
            result = self.trader.execute(order)
            results.append(result)
            self._log_order(order.side_cn, result)
        self.state.finish_fire(entry, [r.to_dict() for r in results])
        left = spec.max_triggers - self.state.fired_count(spec.name)
        if left <= 0:
            log.warning("  规则 %s 已达到触发次数上限，不再监控", spec.name)
        else:
            log.warning("  规则 %s 还可触发 %d 次，%.0f 秒冷却后重新开始监控", spec.name, left, spec.cooldown_seconds)
        log.warning("=" * 72)
        return entry

    @staticmethod
    def _log_order(side_cn: str, result: OrderResult) -> None:
        for note in result.notes:
            log.warning("  提示: %s", note)
        if not result.ok:
            log.error("  下单失败: %s %s —— %s", side_cn, result.symbol, result.error)
        elif result.dry_run:
            ref = "，参考价 %s" % result.ref_price if result.ref_price else ""
            qty = result.quantity or "?"
            log.warning("  [模拟] 本应%s %s，数量 %s%s（模拟模式没有真实下单）", side_cn, result.symbol, qty, ref)
        else:
            log.warning(
                "  已下单: %s %s，数量 %s，成交 %s，均价 %s，状态 %s，订单号 %s",
                side_cn, result.symbol, result.quantity, result.executed_qty or "?",
                result.avg_price or "?", result.status or "?", result.order_id or "?",
            )

    # ------------------------------------------------------------------ 状态显示 / 维护

    def describe(self, watch: Watch) -> str:
        """一行状态：当前报价、触发线在哪、还差多少点。"""
        quote, trigger = watch.quote, watch.rule.spec.trigger
        if quote is None:
            return "暂时拿不到盘口"
        up = trigger.direction == "up"
        text = "买一 %s 卖一 %s 显示概率 %s" % (pct(quote.bid), pct(quote.ask), pct(quote.display))
        signal = watch.signal
        line = trigger_line(trigger, signal) if signal is not None else None
        current = current_price(quote, trigger)
        raw = quote.bid if up else quote.ask
        if trigger.price_mode == "strict" and current is not None and raw is not None and abs(current - raw) > 1e-9:
            # 最优价上的挂单太少，往里数到挂单金额够了的那一档才算数
            text += "（有效%s价 %s）" % ("买" if up else "卖", pct(current))
        if line is not None and signal is not None:
            text += " | 触发线 %s（%.0f秒内%s %s %s %g 点）" % (
                pct(line), trigger.window_seconds, "最低" if up else "最高", pct(signal.extreme),
                "+" if up else "-", trigger.points,
            )
            if current is not None:
                gap = (line - current) if up else (current - line)
                text += "，还差 %.1f 点" % (gap * 100) if gap > 0 else "，已达到"
            text += " | 常态价 %s" % pct(signal.normal)
        if quote.display is None:
            text += " | 价差过大且没有最新成交价，暂时无法建立基准"
        elif current is None:
            text += " | %s盘挂单金额不足 %g 美元，暂不判断" % ("买" if up else "卖", trigger.min_depth_usd)
        return text

    def heartbeat(self) -> None:
        for rt in self.rules:
            if self.exhausted(rt):
                continue
            for watch in rt.active_watches:
                log.info("[%s] %s  %s", rt.spec.name, watch.label, self.describe(watch))
        if self._binance_down:
            log.warning("币安仍然连不上：此时即使触发也无法下单")

    def _keepalive(self) -> None:
        """实盘模式下定期碰一下币安：连不上时提前告警，而不是等到触发那一刻才发现。"""
        problem = self.trader.keepalive()
        if problem and not self._binance_down:
            log.warning("连不上币安（%s）。恢复之前即使触发也无法下单，请检查网络/代理", problem)
        elif not problem and self._binance_down:
            log.info("币安连接恢复")
        self._binance_down = bool(problem)

    def refresh_markets(self) -> None:
        """确认监控中的市场是否已经关闭/结算，关闭的不再监控。"""
        self._last_refresh = self.clock()
        by_event: Dict[str, List[Watch]] = {}
        for watch in self._live_watches():
            watch.missing = 0
            by_event.setdefault(watch.market.event_slug, []).append(watch)
        for event_slug, watches in by_event.items():
            try:
                if event_slug:
                    latest = {m.id: m for m in self.pm.event_markets(event_slug)}
                else:
                    latest = {}
                    for watch in watches:
                        market = self.pm.market_by_slug(watch.market.slug)
                        if market is not None:
                            latest[market.id] = market
            except PolymarketError as exc:
                log.debug("刷新市场状态失败: %s", exc)
                continue
            for watch in watches:
                market = latest.get(watch.market.id)
                if market is not None and not market.is_open:
                    watch.active = False
                    watch.quote = None
                    log.warning("[%s] 市场「%s」已经关闭/结算，停止监控", watch.rule.spec.name, watch.market.title)
        for rt in self.rules:
            if rt.watches and not rt.active_watches and not self.exhausted(rt):
                log.warning("规则 %s 的市场已全部关闭，这条规则不会再触发", rt.spec.name)

    def _periodic(self) -> None:
        now = self.clock()
        settings = self.config.settings
        if settings.heartbeat_seconds > 0 and (
            self._last_heartbeat is None or now - self._last_heartbeat >= settings.heartbeat_seconds
        ):
            self._last_heartbeat = now
            self.heartbeat()
        if not self.trader.dry_run and (
            self._last_keepalive is None or now - self._last_keepalive >= _KEEPALIVE_SECONDS
        ):
            self._last_keepalive = now
            self._keepalive()
        since = now - (self._last_refresh if self._last_refresh is not None else now)
        book_gone = any(w.missing >= _MISSING_BEFORE_REFRESH for w in self._live_watches())
        if since >= settings.refresh_seconds or (book_gone and since >= _MIN_REFRESH_GAP):
            self.refresh_markets()

    def _poll_failed(self, exc: Exception) -> None:
        self._fail_count += 1
        if self._fail_since is None:
            self._fail_since = self.clock()
        if self._fail_count == 1 or self._fail_count % 30 == 0:
            log.warning("取 Polymarket 行情失败（连续第 %d 次）: %s", self._fail_count, exc)

    def _poll_ok(self) -> None:
        if self._fail_count:
            log.info("Polymarket 行情恢复（中断约 %.0f 秒）", self.clock() - (self._fail_since or self.clock()))
        self._fail_count = 0
        self._fail_since = None

    # ------------------------------------------------------------------ 主循环

    def stop(self) -> None:
        self._stop = True

    def run_forever(self) -> None:
        interval = self.config.settings.poll_interval
        while not self._stop:
            started = self.clock()
            try:
                self.poll_once()
                self._periodic()
            except Exception:  # noqa: BLE001 - 长期运行的程序不能因为一次意外就退出
                log.exception("主循环出现意外错误，稍后继续")
            if self.finished():
                log.info("所有规则都已触发完毕或市场已关闭，程序退出")
                break
            delay = interval
            if self._fail_count:  # 接口出错时放慢一点，免得雪上加霜
                delay = max(interval, min(interval * 2 ** min(self._fail_count, 6), _MAX_BACKOFF))
            self.sleep(max(0.05, delay - (self.clock() - started)))
