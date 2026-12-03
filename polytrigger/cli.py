"""命令行入口。

  python -m polytrigger run               启动监控
  python -m polytrigger check             检查配置、查看当前行情（不下单、不改账户设置）
  python -m polytrigger markets <链接>    列出某个事件下有哪些子市场
  python -m polytrigger reset [规则名]    清除触发记录，让规则可以再次触发
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from logging.handlers import RotatingFileHandler
from typing import List, Optional

from . import __version__
from .binance import BinanceError, BinanceFutures, Trader
from .config import Config, ConfigError, RuleSpec, load_config, load_env_file
from .engine import Engine, EngineError, current_price, pct, trigger_line
from .polymarket import PolymarketClient, PolymarketError, make_quote, make_session, needs_last_trade, parse_market_ref
from .state import StateStore

log = logging.getLogger("polytrigger")


def setup_logging(log_file: str = "", verbose: bool = False) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:  # Windows 控制台默认编码可能显示不了部分字符
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()
    log.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    log.addHandler(console)
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        file_handler = RotatingFileHandler(log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(formatter)
        log.addHandler(file_handler)


def build_engine(config: Config, force_dry_run: bool = False, persist: bool = True) -> Engine:
    settings = config.settings
    dry_run = settings.dry_run or force_dry_run
    pm = PolymarketClient(make_session(settings.proxy), config.polymarket.gamma_url, config.polymarket.clob_url)
    client = BinanceFutures(
        config.binance.url,
        api_key=os.environ.get("BINANCE_API_KEY", "").strip(),
        api_secret=os.environ.get("BINANCE_API_SECRET", "").strip(),
        session=make_session(settings.proxy),
        recv_window=config.binance.recv_window,
    )
    # 模拟模式的触发记录只放在内存里，不会占用实盘的触发次数
    state = StateStore(settings.state_file if (persist and not dry_run) else None)
    return Engine(config, pm, Trader(client, dry_run=dry_run), state)


def rule_summary(rule: RuleSpec) -> str:
    trigger = rule.trigger
    orders = "；".join(
        "%s %s %s%s" % (o.side_cn, o.symbol, o.size_text, "（%dx）" % o.leverage if o.leverage else "")
        for o in rule.orders
    )
    return "%.0f 秒内%s ≥ %g 点 → %s" % (
        trigger.window_seconds, "上涨" if trigger.direction == "up" else "下跌", trigger.points, orders,
    )


def print_plan(engine: Engine) -> None:
    for rt in engine.rules:
        if engine.exhausted(rt):
            continue
        log.info("规则 %s：%s", rt.spec.name, rule_summary(rt.spec))
        for watch in rt.watches:
            log.info("    监控 %s  （%s）", watch.label, watch.market.question)


# --------------------------------------------------------------------------- 子命令


def cmd_run(args: argparse.Namespace, config: Config) -> int:
    setup_logging(config.settings.log_file, args.verbose)
    engine = build_engine(config, force_dry_run=args.dry_run)
    dry_run = engine.trader.dry_run
    log.info("polytrigger %s 启动，配置文件 %s", __version__, os.path.abspath(config.path))
    if dry_run:
        log.info("当前是【模拟模式】：只监控和打印，不会真实下单。确认无误后把 settings.dry_run 改成 false")
    else:
        log.warning("当前是【实盘模式】：触发后会在币安%s真实下单！", "测试网" if config.binance.testnet else "")
    engine.setup(apply=True)
    print_plan(engine)

    def on_terminate(signum, frame):  # noqa: ANN001
        log.info("收到停止信号，准备退出")
        engine.stop()

    try:
        signal.signal(signal.SIGTERM, on_terminate)
    except (ValueError, AttributeError):
        pass
    log.info("开始监控，每 %g 秒查一次盘口（Ctrl+C 停止）", config.settings.poll_interval)
    try:
        engine.run_forever()
    except KeyboardInterrupt:
        log.info("已停止")
    return 0


def cmd_check(args: argparse.Namespace, config: Config) -> int:
    setup_logging("", args.verbose)
    engine = build_engine(config, persist=True)
    log.info("配置文件 %s 格式正确，当前是%s", os.path.abspath(config.path),
             "【模拟模式】" if engine.trader.dry_run else "【实盘模式】")
    engine.setup(apply=False)
    if not engine.fetch_quotes():
        log.error("拿不到 Polymarket 盘口，请检查网络/代理")
        return 1
    now = engine.now()
    for rt in engine.rules:
        if engine.exhausted(rt):
            continue
        trigger = rt.spec.trigger
        up = trigger.direction == "up"
        log.info("规则 %s：%s", rt.spec.name, rule_summary(rt.spec))
        for watch in rt.watches:
            quote = watch.quote
            if quote is not None:
                # 只喂一次观察用于显示，不会触发任何下单
                watch.signal = watch.detector.observe(now, current_price(quote, trigger), quote.display)
            log.info("    %s  %s", watch.label, engine.describe(watch))
            line = trigger_line(trigger, watch.signal) if watch.signal is not None else None
            if line is not None and ((up and line > 0.999) or (not up and line < 0.001)):
                log.warning("      注意：当前概率 %s，再%s %g 点已经超出范围，这个市场眼下不可能触发",
                            pct(quote.display if quote else None), "涨" if up else "跌", trigger.points)
    if args.test_order:
        log.info("向币安发送测试订单（只校验签名和参数，不会成交）")
        ok = True
        for rt in engine.rules:
            for order in rt.spec.orders:
                result = engine.trader.execute(order, test=True)
                if result.ok:
                    log.info("    测试通过: %s %s 数量 %s", order.side_cn, order.symbol, result.quantity)
                else:
                    ok = False
                    log.error("    测试失败: %s %s —— %s", order.side_cn, order.symbol, result.error)
        return 0 if ok else 1
    return 0


def cmd_markets(args: argparse.Namespace, config: Optional[Config]) -> int:
    setup_logging("", args.verbose)
    proxy = config.settings.proxy if config else ""
    pm = PolymarketClient(make_session(proxy), *((config.polymarket.gamma_url, config.polymarket.clob_url) if config else ()))
    event_slug, market_slug, bare = parse_market_ref(args.url)
    markets = pm.event_markets(event_slug or bare or "") if (event_slug or bare) else []
    if not markets:
        single = pm.market_by_slug(market_slug or bare or "")
        markets = [single] if single else []
    if not markets:
        log.error("在 Polymarket 上找不到 %s", args.url)
        return 1
    tokens = [t for m in markets if m.is_open for t in m.token_ids]
    books = pm.books(tokens) if tokens else {}
    need = [t for t in tokens if t in books and needs_last_trade(books[t])]
    lasts = pm.last_trades(need) if need else {}
    log.info("共 %d 个子市场（match 里填引号中的标题即可）:", len(markets))
    for market in sorted(markets, key=lambda m: (not m.is_open, m.title)):
        if not market.is_open:
            log.info("  [已关闭] \"%s\"", market.title)
            continue
        prices = []
        for outcome, token in zip(market.outcomes, market.token_ids):
            book = books.get(token)
            display = make_quote(book, lasts.get(token), 0).display if book else None
            prices.append("%s %s" % (outcome, pct(display)))
        log.info("  [交易中] \"%s\"   %s", market.title, " / ".join(prices))
    return 0


def cmd_reset(args: argparse.Namespace, config: Config) -> int:
    setup_logging("", args.verbose)
    store = StateStore(config.settings.state_file)
    cleared = store.reset(args.rule)
    if cleared:
        log.info("已清除触发记录: %s", "、".join(cleared))
    else:
        log.info("没有需要清除的触发记录%s", "（规则 %s 还没触发过）" % args.rule if args.rule else "")
    return 0


# --------------------------------------------------------------------------- 入口


def main(argv: Optional[List[str]] = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-c", "--config", default=argparse.SUPPRESS, help="配置文件路径（默认 config.yaml）")
    common.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help="输出调试信息")

    parser = argparse.ArgumentParser(
        prog="python -m polytrigger",
        description="监控 Polymarket 概率异动，触发后在币安合约下单",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", metavar="命令")
    p_run = sub.add_parser("run", parents=[common], help="启动监控")
    p_run.add_argument("--dry-run", action="store_true", help="强制模拟模式（无视配置里的 dry_run）")
    p_check = sub.add_parser("check", parents=[common], help="检查配置并查看当前行情（不下单、不改账户设置）")
    p_check.add_argument("--test-order", action="store_true", help="额外向币安发测试订单，校验密钥和参数（不会成交）")
    p_markets = sub.add_parser("markets", parents=[common], help="列出某个事件下的子市场")
    p_markets.add_argument("url", help="Polymarket 事件链接")
    p_reset = sub.add_parser("reset", parents=[common], help="清除触发记录，让规则可以再次触发")
    p_reset.add_argument("rule", nargs="?", help="规则名；不填则清除全部")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    config_path = getattr(args, "config", "config.yaml")
    args.verbose = getattr(args, "verbose", False)

    try:
        for directory in (os.path.dirname(os.path.abspath(config_path)), os.getcwd()):
            load_env_file(os.path.join(directory, ".env"))
        if args.command == "markets":
            config = load_config(config_path) if os.path.exists(config_path) else None
            return cmd_markets(args, config)
        config = load_config(config_path)
        handler = {"run": cmd_run, "check": cmd_check, "reset": cmd_reset}[args.command]
        return handler(args, config)
    except (ConfigError, PolymarketError, BinanceError, EngineError, RuntimeError) as exc:
        if not log.handlers:
            setup_logging()
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 130
