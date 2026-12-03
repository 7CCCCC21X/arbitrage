"""主循环的端到端测试：假 Polymarket + 假币安 + 可拨动的时钟。

每个测试都是一段"剧本"：摆好盘口、推进时间，看程序有没有在该下单的时候下单、
不该下单的时候忍住。默认场景与实际配置一致：
  12月15日市场 买一 26% / 卖一 30%（显示 28%），12月31日市场 买一 64.6% / 卖一 66.5%，
  规则是"5 分钟内涨 20 点 → 做空 PREDICTUSDT 100 USDT"。
"""
import json
import logging
import os

import pytest

from polytrigger.binance import BinanceFutures, Trader
from polytrigger.config import parse_config
from polytrigger.engine import Engine, EngineError
from polytrigger.polymarket import PolymarketClient, PolymarketError
from polytrigger.state import StateStore

from .conftest import FakeClock
from .fakes import FakeBinance, FakePolymarket, FakeSession

EVENT_URL = "https://polymarket.com/zh/event/will-predictfun-launch-a-token-by"
DEC15, DEC31 = "December 15, 2026", "December 31, 2026"
RULE = "predict-tge"


class World:
    def __init__(self, gamma_event, tmp_path):
        self.pm = FakePolymarket(gamma_event)
        self.bn = FakeBinance()
        self.clock = FakeClock()
        self.tmp_path = tmp_path
        self.state_path = str(tmp_path / "state.json")
        self.slept = 0.0  # 系统时间比单调时钟多走的秒数（模拟电脑休眠）
        self.dec15, self.dec31 = self.pm.token(DEC15), self.pm.token(DEC31)
        self.pm.set_book(self.dec15, 0.26, 0.30)
        self.pm.set_book(self.dec31, 0.646, 0.665)

    def wall(self):
        return 1_796_000_000.0 + self.clock.now + self.slept

    def config(self, dry_run=False, rules=None, **rule):
        base = {
            "name": RULE,
            "markets": [{"url": EVENT_URL, "match": [DEC15, DEC31], "outcome": "Yes"}],
            "trigger": {"direction": "up", "points": 20, "window_seconds": 300, "confirm_seconds": 2},
            "orders": [{"symbol": "PREDICTUSDT", "side": "short", "usdt": 100, "leverage": 2}],
        }
        base.update(rule)
        return parse_config({
            "settings": {"dry_run": dry_run, "state_file": self.state_path, "log_file": ""},
            "rules": rules if rules is not None else [base],
        })

    def engine(self, config=None, setup=True):
        config = config or self.config()
        dry_run = config.settings.dry_run
        pm = PolymarketClient(FakeSession(self.pm), "http://gamma.test", "http://clob.test")
        client = BinanceFutures("http://binance.test", FakeBinance.API_KEY, FakeBinance.API_SECRET,
                                session=FakeSession(self.bn))
        trader = Trader(client, dry_run=dry_run, sleep=self.clock.sleep, clock=self.clock)
        state = StateStore(None if dry_run else config.settings.state_file)
        engine = Engine(config, pm, trader, state, clock=self.clock, wall=self.wall, sleep=self.clock.sleep)
        if setup:
            engine.setup()
        return engine

    def run(self, engine, seconds):
        """每秒轮询一次，持续 seconds 秒，返回期间所有触发记录。"""
        events = []
        for _ in range(int(seconds)):
            events.extend(engine.poll_once())
            self.clock.advance(1.0)
        return events

    def spike(self, token=None, bid=0.50, ask=0.54):
        self.pm.set_book(token or self.dec15, bid, ask)

    def calm(self):
        self.pm.set_book(self.dec15, 0.26, 0.30)

    def orders(self):
        return [params for method, path, params in self.bn.calls if method == "POST" and path == "/fapi/v1/order"]

    def saved(self):
        with open(self.state_path, "r", encoding="utf-8") as f:
            return json.load(f)["rules"]

    def book_requests(self):
        return self.pm.calls.count(("POST", "/books"))


@pytest.fixture
def world(gamma_event, tmp_path):
    return World(gamma_event, tmp_path)


def put_book(pm, token, bids, asks):
    """摆一个多档位的盘口（set_book 只能摆一档）。"""
    pm.books[token] = {
        "market": "0xfake", "asset_id": token, "timestamp": "0", "hash": "x",
        "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
        "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
    }


# ---------------------------------------------------------------- 核心流程


def test_calm_market_never_trades(world):
    engine = world.engine()
    events = []
    for i in range(600):  # 10 分钟，价格在 1 个点内来回晃
        world.pm.set_book(world.dec15, 0.26 + 0.01 * (i % 2), 0.30)
        events.extend(engine.poll_once())
        world.clock.advance(1.0)
    assert events == [] and world.orders() == []
    assert not os.path.exists(world.state_path)
    assert world.bn.leverage == {"PREDICTUSDT": 2}  # 启动时已经把杠杆设好，触发时不用再设
    assert ("POST", "/last-trades-prices") not in world.pm.calls  # 价差小的时候不需要多请求一次成交价


def test_spike_shorts_predict_exactly_once(world):
    engine = world.engine()
    assert world.run(engine, 60) == []

    world.spike()  # 12月15日市场：28% -> 买一 50%
    assert engine.poll_once() == []  # 第 0 秒：发现异动，开始计时
    world.clock.advance(1.0)
    assert engine.poll_once() == []  # 第 1 秒：还在确认
    world.clock.advance(1.0)
    events = engine.poll_once()  # 第 2 秒：确认，下单
    world.clock.advance(1.0)

    assert len(events) == 1
    event = events[0]
    assert event["rule"] == RULE and event["mode"] == "实盘" and event["status"] == "done"
    assert event["market"] == "Will Predict.fun launch a token by December 15, 2026?"
    assert (event["outcome"], event["direction"]) == ("Yes", "up")
    assert event["price"] == pytest.approx(0.50) and event["from"] == pytest.approx(0.28)
    assert event["normal"] == pytest.approx(0.28) and event["move_points"] == 22.0
    (result,) = event["orders"]
    assert result["ok"] and result["quantity"] == "810" and result["status"] == "FILLED"

    (order,) = world.orders()
    assert (order["symbol"], order["side"], order["type"], order["quantity"]) == ("PREDICTUSDT", "SELL", "MARKET", "810")

    # 之后价格继续涨也不会再下单，而且规则用完后不再白白请求行情
    polls_before = world.book_requests()
    world.spike(bid=0.80, ask=0.84)
    assert world.run(engine, 600) == []
    assert len(world.orders()) == 1 and engine.finished()
    assert world.book_requests() == polls_before

    saved = world.saved()[RULE]
    assert saved["fired_count"] == 1 and saved["last_fired_at"] == pytest.approx(world.wall() - 601, abs=2)
    assert saved["history"][0]["status"] == "done" and saved["history"][0]["orders"][0]["order_id"] == "1001"


def test_restart_after_trigger_refuses_to_trade_again(world, caplog):
    engine = world.engine()
    world.run(engine, 30)
    world.spike()
    assert len(world.run(engine, 5)) == 1

    caplog.set_level(logging.INFO, logger="polytrigger")
    with pytest.raises(EngineError, match="没有可以监控的市场"):
        world.engine()  # 重启：同一个状态文件
    assert "reset %s" % RULE in caplog.text  # 提示用户怎么重新启用
    assert len(world.orders()) == 1

    assert StateStore(world.state_path).reset(RULE) == [RULE]
    restarted = world.engine()  # reset 之后可以重新开始监控
    assert len(restarted.rules[0].watches) == 2 and not restarted.finished()


@pytest.mark.parametrize("limits", [{}, {"max_triggers": 5, "cooldown_seconds": 0}])
def test_both_markets_spiking_together_trade_once(world, limits):
    """两个市场同时暴涨（真发币时就会这样）是同一件事，只下一单——即使规则允许多次触发、没有冷却期。"""
    engine = world.engine(world.config(**limits))
    world.run(engine, 60)
    world.spike(world.dec15, 0.50, 0.54)
    world.spike(world.dec31, 0.87, 0.89)
    events = world.run(engine, 10)
    assert len(events) == 1 and len(world.orders()) == 1


def test_second_market_alone_triggers_too(world):
    engine = world.engine()
    world.run(engine, 60)
    world.spike(world.dec31, 0.87, 0.89)  # 只有 12月31日市场涨：65.6% -> 87%
    events = world.run(engine, 10)
    assert len(events) == 1 and "December 31, 2026" in events[0]["market"]
    assert events[0]["from"] == pytest.approx(0.6555) and len(world.orders()) == 1


def test_gradual_climb_within_window_triggers(world):
    engine = world.engine()
    world.run(engine, 60)
    events = []
    for step in range(1, 13):  # 每 10 秒涨 2 个点，两分钟涨 24 点
        world.pm.set_book(world.dec15, 0.26 + 0.02 * step, 0.30 + 0.02 * step)
        events.extend(world.run(engine, 10))
    assert len(events) == 1
    assert events[0]["price"] == pytest.approx(0.48)  # 买一到 48%（比 28% 高 20 点）就触发，不用等涨完


def test_slow_climb_over_an_hour_is_not_sudden(world):
    engine = world.engine()
    events = []
    for step in range(60):  # 每分钟涨 0.5 个点，一小时涨 30 点：任何 5 分钟内都只有 2.5 点
        world.pm.set_book(world.dec15, 0.26 + 0.005 * step, 0.30 + 0.005 * step)
        events.extend(world.run(engine, 60))
    assert events == [] and world.orders() == []


# ---------------------------------------------------------------- 假信号


def test_thin_book_sweep_does_not_trigger_until_bids_follow(world):
    """卖盘被扫光：网页显示概率（取最新成交价）跳到 55%，但没人愿意在高位挂买单。"""
    engine = world.engine()
    world.run(engine, 60)
    world.pm.set_book(world.dec15, 0.26, 0.60, last=0.55)
    assert world.run(engine, 30) == []
    watch = engine.rules[0].watches[0]
    assert watch.quote.display == pytest.approx(0.55) and watch.quote.firm_bid == pytest.approx(0.26)
    assert ("POST", "/last-trades-prices") in world.pm.calls

    world.pm.set_book(world.dec15, 0.50, 0.60)  # 买盘跟上来了，这才是真的涨
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["price"] == pytest.approx(0.50)


def test_display_mode_does_trigger_on_the_same_sweep(world):
    trigger = {"points": 20, "window_seconds": 300, "confirm_seconds": 2, "price_mode": "display"}
    engine = world.engine(world.config(trigger=trigger))
    world.run(engine, 60)
    world.pm.set_book(world.dec15, 0.26, 0.60, last=0.55)
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["price"] == pytest.approx(0.55)


def test_dust_bid_is_not_a_real_price(world):
    """有人在 50% 挂了 5 美元的买单：买一价和网页显示概率都变了，但这点钱不算数。"""
    engine = world.engine()
    world.run(engine, 60)
    put_book(world.pm, world.dec15, bids=[(0.50, 10), (0.26, 1000)], asks=[(0.54, 1000)])
    assert world.run(engine, 30) == []
    watch = engine.rules[0].watches[0]
    assert watch.quote.display == pytest.approx(0.52) and watch.quote.firm_bid == pytest.approx(0.26)
    assert "有效买价 26.0%" in engine.describe(watch)

    put_book(world.pm, world.dec15, bids=[(0.50, 400), (0.26, 1000)], asks=[(0.54, 1000)])  # 200 美元，算数
    assert len(world.run(engine, 5)) == 1


def test_blip_shorter_than_confirm_is_ignored(world, caplog):
    caplog.set_level(logging.INFO, logger="polytrigger")
    engine = world.engine()
    world.run(engine, 60)
    world.spike()
    assert world.run(engine, 1) == []  # 只出现了 1 秒
    world.calm()
    assert world.run(engine, 60) == [] and world.orders() == []
    assert "再持续 2.0 秒就触发" in caplog.text and "取消本次信号" in caplog.text


def test_rebound_to_normal_after_a_dump_is_not_a_spike(world):
    """程序恰好在砸盘期间启动，随后价格拉回原位：靠启动时回填的历史识别出这只是回到常态。"""
    now = world.wall()
    world.pm.history[world.dec15] = [{"t": int(now - 3600 + 60 * i), "p": 0.53} for i in range(60)]
    world.pm.set_book(world.dec15, 0.28, 0.32)  # 启动时显示 30%
    engine = world.engine()
    world.run(engine, 20)
    world.pm.set_book(world.dec15, 0.52, 0.54)  # 拉回 53%：比低点高 22 点，但只是回到一小时来的常态
    assert world.run(engine, 300) == [] and world.orders() == []

    world.pm.set_book(world.dec15, 0.75, 0.77)  # 真的远远超过常态价（且比 5 分钟内低点高 20 点以上）
    assert len(world.run(engine, 5)) == 1


def test_same_rebound_without_history_would_trigger(world):
    """对照组：拿不到历史时就认不出反弹——说明上一个测试确实是历史回填在起作用。"""
    world.pm.set_book(world.dec15, 0.28, 0.32)
    engine = world.engine()
    world.run(engine, 20)
    world.pm.set_book(world.dec15, 0.52, 0.54)
    assert len(world.run(engine, 5)) == 1


def test_move_that_happened_before_startup_is_ignored(world):
    now = world.wall()
    world.pm.history[world.dec15] = [{"t": int(now - 3600 + 60 * i), "p": 0.28} for i in range(59)]
    world.spike()  # 启动时已经是 50%：什么时候涨的不知道，不追
    engine = world.engine()
    assert world.run(engine, 600) == [] and world.orders() == []


def test_history_failure_does_not_block_startup(world, monkeypatch, caplog):
    engine = world.engine(setup=False)

    def broken(token_id, start_ts, end_ts):
        raise PolymarketError("Polymarket 返回 HTTP 500: oops", status=500)

    monkeypatch.setattr(engine.pm, "price_history", broken)
    engine.setup()
    assert "取历史价格失败" in caplog.text
    world.run(engine, 60)
    world.spike()
    assert len(world.run(engine, 5)) == 1


# ---------------------------------------------------------------- 行情中断 / 盘口异常


def test_spike_during_outage_is_caught_when_data_returns(world, caplog):
    """Polymarket 接口挂了 40 秒，期间价格涨了 24 点：28% 是 40 秒前亲眼看到的，仍然是"5 分钟内涨 20 点"。"""
    engine = world.engine()
    world.run(engine, 60)
    world.pm.fail_books = 40
    world.spike()
    assert world.run(engine, 40) == []
    assert "取 Polymarket 行情失败" in caplog.text
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["from"] == pytest.approx(0.28)
    assert "行情恢复" in caplog.text and "行情中断了约 41 秒" in caplog.text


def test_move_during_outage_longer_than_window_is_not_chased(world):
    engine = world.engine()
    world.run(engine, 60)
    world.pm.fail_books = 400  # 接口挂了 6 分多钟，比 5 分钟的窗口还长
    world.spike()
    assert world.run(engine, 400) == []
    assert world.run(engine, 600) == [] and world.orders() == []  # 恢复后看到的已经是旧闻，不下单

    world.spike(bid=0.74, ask=0.76)  # 在新价位上又涨了 20 点以上：这是新行情，照常触发
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["from"] == pytest.approx(0.52)


def test_computer_sleep_is_not_mistaken_for_a_sudden_move(world):
    """电脑休眠 8 小时：Linux / macOS 的单调时钟休眠时不走，但系统时间会走。醒来看到的变化不算"突然"。"""
    engine = world.engine()
    world.run(engine, 60)
    world.slept += 8 * 3600
    world.spike()  # 这 8 小时里价格慢慢涨到了 50%
    assert world.run(engine, 600) == [] and world.orders() == []

    world.spike(bid=0.74, ask=0.76)  # 醒来之后真正的暴涨照常触发
    assert len(world.run(engine, 5)) == 1


def test_short_sleep_within_window_still_counts(world):
    engine = world.engine()
    world.run(engine, 60)
    world.slept += 120  # 只休眠了 2 分钟，期间涨了 22 点：确实是 5 分钟内的事
    world.spike()
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["from"] == pytest.approx(0.28)


def test_system_clock_set_backwards_is_harmless(world):
    engine = world.engine()
    world.run(engine, 60)
    world.slept -= 7200  # 系统时间被往回拨了两小时
    assert world.run(engine, 60) == []
    world.spike()
    assert len(world.run(engine, 5)) == 1


@pytest.mark.parametrize("history_available", [True, False])
def test_history_is_patched_after_a_long_gap(world, history_available):
    """长时间中断后要用历史数据把空白补上，否则会拿中断前的旧价格当"常态"，认不出砸盘后的拉回。"""
    world.pm.set_book(world.dec15, 0.28, 0.32)  # 中断前是 30%
    engine = world.engine()
    world.run(engine, 60)

    world.clock.advance(1800)  # 中断 30 分钟；期间价格其实早就涨到 53% 并稳定在那里
    if history_available:
        start = world.wall() - 1800
        world.pm.history[world.dec15] = [{"t": int(start + 60 * i), "p": 0.53} for i in range(1, 30)]
    world.pm.set_book(world.dec15, 0.52, 0.54)
    assert world.run(engine, 30) == []

    world.pm.set_book(world.dec15, 0.28, 0.32)  # 被砸到 30%……
    world.run(engine, 60)
    world.pm.set_book(world.dec15, 0.52, 0.54)  # ……又拉回 53%：只是回到常态
    events = world.run(engine, 300)
    assert len(events) == (0 if history_available else 1)  # 拿不到历史时认不出来（对照组）


def test_empty_or_one_sided_books_never_trigger_or_crash(world):
    engine = world.engine()
    world.run(engine, 30)
    watch = engine.rules[0].watches[0]

    world.pm.set_book(world.dec15, None, 0.30, last=0.28)  # 买盘被撤光
    assert world.run(engine, 10) == []
    assert "买盘挂单金额不足 50 美元" in engine.describe(watch)

    world.pm.set_book(world.dec15, None, None)  # 两边都空，也没有成交价
    world.pm.lasts.pop(world.dec15)
    assert world.run(engine, 10) == []
    assert "无法建立基准" in engine.describe(watch)

    world.pm.set_book(world.dec15, 0.01, 0.99, last=0.90)  # 价差极大，只有一笔离谱的成交
    assert world.run(engine, 10) == [] and world.orders() == []

    world.calm()
    world.run(engine, 400)
    world.spike()  # 恢复正常后照常工作
    assert len(world.run(engine, 5)) == 1


def test_status_line(world):
    engine = world.engine()
    world.run(engine, 1)
    dec15, dec31 = engine.rules[0].watches
    assert dec15.label == "December 15, 2026 [Yes]"
    assert engine.describe(dec15) == (
        "买一 26.0% 卖一 30.0% 显示概率 28.0% | 触发线 48.0%（300秒内最低 28.0% + 20 点），还差 22.0 点 | 常态价 28.0%"
    )
    assert "触发线 85.5%" in engine.describe(dec31) and "还差 20.9 点" in engine.describe(dec31)


# ---------------------------------------------------------------- 模拟模式


def test_dry_run_reports_but_never_orders(world, caplog):
    caplog.set_level(logging.INFO, logger="polytrigger")
    engine = world.engine(world.config(dry_run=True))
    world.run(engine, 60)
    world.spike()
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["mode"] == "模拟"
    (result,) = events[0]["orders"]
    assert result["dry_run"] and result["quantity"] == "810" and "order_id" not in result
    assert world.bn.paths("POST") == []  # 模拟模式连杠杆都不会去设
    assert not os.path.exists(world.state_path)  # 也不占用实盘的触发次数
    assert "[模拟] 本应做空 PREDICTUSDT，数量 810" in caplog.text
    assert engine.finished()

    again = world.engine(world.config(dry_run=True))  # 重启后可以再演练一遍
    assert len(again.rules[0].watches) == 2


def test_dry_run_keeps_working_when_binance_is_unreachable(world):
    world.bn.geo_blocked = True
    engine = world.engine(world.config(dry_run=True))
    world.run(engine, 60)
    world.spike()
    events = world.run(engine, 5)
    assert len(events) == 1 and events[0]["orders"][0]["ok"]


def test_live_mode_refuses_to_start_when_binance_is_unreachable(world):
    world.bn.geo_blocked = True
    with pytest.raises(Exception) as err:
        world.engine()
    assert "451" in str(err.value)


# ---------------------------------------------------------------- 下单结果与触发次数


def test_rejected_order_still_uses_up_the_trigger(world, caplog):
    """下单被拒（例如保证金不足）也算触发过一次：信号已经过去，反复重试只会在更差的价位开仓。"""
    engine = world.engine()
    world.run(engine, 60)
    world.bn.script = ["margin"]
    world.spike()
    events = world.run(engine, 5)
    assert len(events) == 1 and not events[0]["orders"][0]["ok"]
    assert "Margin is insufficient" in events[0]["orders"][0]["error"]
    assert "下单失败" in caplog.text
    assert engine.finished() and world.run(engine, 60) == []
    assert world.saved()[RULE]["fired_count"] == 1 and world.bn.orders == {}


def test_crash_between_trigger_and_order_never_reorders(world, monkeypatch, caplog):
    engine = world.engine()
    world.run(engine, 30)
    world.spike()

    def crash(order, test=False):
        raise KeyboardInterrupt  # 模拟程序在下单途中被杀掉

    monkeypatch.setattr(engine.trader, "execute", crash)
    with pytest.raises(KeyboardInterrupt):
        world.run(engine, 5)
    saved = world.saved()[RULE]
    assert saved["fired_count"] == 1 and saved["history"][0]["status"] == "pending"  # 下单前就已落盘

    caplog.clear()
    with pytest.raises(EngineError):
        world.engine()  # 重启：不会重新下单，并提醒用户去币安确认
    assert "下单结果未知" in caplog.text and "请到币安确认持仓" in caplog.text
    assert world.saved()[RULE]["history"][0]["status"] == "unknown"
    assert world.orders() == []


def test_check_mode_leaves_unfinished_marker_alone(world, monkeypatch):
    engine = world.engine(world.config(max_triggers=2))
    world.run(engine, 30)
    world.spike()
    monkeypatch.setattr(engine.trader, "execute", lambda order, test=False: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        world.run(engine, 5)
    before = world.bn.paths("POST")

    checker = world.engine(world.config(max_triggers=2), setup=False)
    checker.setup(apply=False)  # check 命令：只读
    assert world.saved()[RULE]["history"][0]["status"] == "pending"
    assert world.bn.paths("POST") == before


def test_cooldown_between_triggers(world, caplog):
    caplog.set_level(logging.INFO, logger="polytrigger")
    engine = world.engine(world.config(max_triggers=2, cooldown_seconds=600))
    world.run(engine, 60)
    world.spike()
    assert len(world.run(engine, 60)) == 1  # 第 62 秒：第一次触发
    assert not engine.finished()

    world.calm()
    world.run(engine, 180)
    world.spike()
    assert world.run(engine, 30) == []  # 第 302 秒又涨 22 点，但还在 600 秒冷却期内
    assert "还在冷却期内" in caplog.text and len(world.orders()) == 1

    world.calm()
    world.run(engine, 470)
    world.spike()
    assert len(world.run(engine, 10)) == 1  # 第 802 秒：冷却期已过，第二次触发
    assert len(world.orders()) == 2 and engine.finished()
    assert world.saved()[RULE]["fired_count"] == 2


def test_same_move_is_not_counted_twice(world):
    engine = world.engine(world.config(max_triggers=5, cooldown_seconds=0))
    world.run(engine, 60)
    world.spike()
    assert len(world.run(engine, 600)) == 1  # 价格一直停在高位：还是同一段行情，只算一次
    world.spike(bid=0.74, ask=0.76)  # 在高位上再涨 20 点以上，才算下一次
    assert len(world.run(engine, 600)) == 1
    assert len(world.orders()) == 2


def test_several_orders_per_rule(world):
    orders = [
        {"symbol": "PREDICTUSDT", "side": "short", "usdt": 100, "leverage": 2},
        {"symbol": "BTCUSDT", "side": "long", "quantity": 0.002},
    ]
    engine = world.engine(world.config(orders=orders))
    world.run(engine, 60)
    world.bn.script = ["margin"]  # 第一笔被拒，不影响第二笔
    world.spike()
    (event,) = world.run(engine, 5)
    assert [o["ok"] for o in event["orders"]] == [False, True]
    assert [(o["symbol"], o["side"], o["quantity"]) for o in world.orders()] == [
        ("PREDICTUSDT", "SELL", "810"), ("BTCUSDT", "BUY", "0.002"),
    ]
    assert list(world.bn.orders.values())[0]["symbol"] == "BTCUSDT"


# ---------------------------------------------------------------- 自定义规则


def test_down_rule_goes_long(world):
    config = world.config(
        name="btc-dip",
        markets=[{"url": EVENT_URL, "match": [DEC31]}],
        trigger={"direction": "down", "points": 15, "window_seconds": 600, "confirm_seconds": 1},
        orders=[{"symbol": "BTCUSDT", "side": "long", "usdt": 500, "leverage": 3, "margin_type": "isolated"}],
    )
    engine = world.engine(config)
    assert world.bn.leverage == {"BTCUSDT": 3} and world.bn.margin_type["BTCUSDT"] == "ISOLATED"
    world.run(engine, 60)
    world.spike(world.dec31, 0.87, 0.89)  # 涨不触发"下跌"规则
    assert world.run(engine, 30) == []
    world.pm.set_book(world.dec31, 0.64, 0.66)
    world.run(engine, 700)
    world.pm.set_book(world.dec31, 0.42, 0.44)  # 65% -> 卖一 44%
    (event,) = world.run(engine, 5)
    assert event["direction"] == "down" and event["price"] == pytest.approx(0.44) and event["from"] == pytest.approx(0.65)
    (order,) = world.orders()
    assert (order["symbol"], order["side"], order["quantity"]) == ("BTCUSDT", "BUY", "0.005")


def test_no_outcome_is_tracked_with_its_own_token(world):
    no_token = world.pm.token(DEC15, "No")
    world.pm.set_book(no_token, 0.70, 0.74)
    config = world.config(
        markets=[{"url": EVENT_URL, "match": [DEC15], "outcome": "No"}],
        trigger={"direction": "down", "points": 20, "confirm_seconds": 0},
    )
    engine = world.engine(config)
    (watch,) = engine.rules[0].watches
    assert watch.token_id == no_token and watch.label == "December 15, 2026 [No]"
    world.run(engine, 60)
    world.spike()  # Yes 的盘口怎么动都与这条规则无关
    assert world.run(engine, 10) == []
    world.pm.set_book(no_token, 0.46, 0.50)  # No 从 72% 跌到卖一 50%
    assert len(world.run(engine, 3)) == 1


def test_market_given_as_single_market_url(world):
    slug = "will-predictfun-launch-a-token-by-december-31-2026"
    config = world.config(markets=["https://polymarket.com/event/will-predictfun-launch-a-token-by/" + slug])
    engine = world.engine(config)
    assert [w.label for w in engine.rules[0].watches] == ["December 31, 2026 [Yes]"]


def test_two_rules_on_the_same_market_act_independently(world):
    rules = [
        {
            "name": "predict-short",
            "markets": [{"url": EVENT_URL, "match": [DEC15]}],
            "trigger": {"points": 20, "confirm_seconds": 0},
            "orders": [{"symbol": "PREDICTUSDT", "side": "short", "usdt": 100}],
        },
        {
            "name": "btc-long-small-move",
            "markets": [{"url": EVENT_URL, "match": [DEC15]}],
            "trigger": {"points": 10, "confirm_seconds": 0},
            "orders": [{"symbol": "BTCUSDT", "side": "long", "usdt": 500}],
        },
        {
            "name": "switched-off",
            "enabled": False,
            "markets": [{"url": "https://polymarket.com/event/does-not-exist"}],
            "trigger": {"points": 1},
            "orders": [{"symbol": "NOPEUSDT", "side": "long", "usdt": 1}],
        },
    ]
    engine = world.engine(world.config(rules=rules))
    assert [rt.spec.name for rt in engine.rules] == ["predict-short", "btc-long-small-move"]  # 停用的规则完全不参与
    world.run(engine, 60)
    world.spike(bid=0.39, ask=0.41)  # 涨 11 点：只够第二条规则
    assert [e["rule"] for e in world.run(engine, 5)] == ["btc-long-small-move"]
    world.spike(bid=0.50, ask=0.52)  # 累计涨 22 点：第一条规则也触发
    assert [e["rule"] for e in world.run(engine, 5)] == ["predict-short"]
    assert [o["symbol"] for o in world.orders()] == ["BTCUSDT", "PREDICTUSDT"]
    assert set(world.saved()) == {"predict-short", "btc-long-small-move"}


def test_all_rules_disabled_is_an_error(world):
    with pytest.raises(EngineError, match="没有启用的规则"):
        world.engine(world.config(enabled=False))


def test_bad_market_reference_names_the_rule(world):
    with pytest.raises(PolymarketError, match="规则 %s.*找不到匹配" % RULE):
        world.engine(world.config(markets=[{"url": EVENT_URL, "match": ["Decembr 15, 2026"]}]))
    with pytest.raises(PolymarketError, match="规则 %s.*没有名为 'Maybe' 的结果" % RULE):
        world.engine(world.config(markets=[{"url": EVENT_URL, "match": [DEC15], "outcome": "Maybe"}]))
    with pytest.raises(PolymarketError, match="找不到事件"):
        world.engine(world.config(markets=["https://polymarket.com/event/no-such-event"]))


# ---------------------------------------------------------------- 市场到期关闭


def test_startup_skips_markets_that_already_closed(world, caplog):
    world.pm.close_market(DEC15)  # 12月15日过后这个市场会结算关闭，配置不用改
    engine = world.engine()
    assert [w.label for w in engine.rules[0].watches] == ["December 31, 2026 [Yes]"]
    assert "「December 15, 2026」已经关闭/结算，跳过" in caplog.text
    world.run(engine, 60)
    world.spike(world.dec31, 0.87, 0.89)
    assert len(world.run(engine, 5)) == 1


def test_startup_fails_when_every_market_is_closed(world):
    world.pm.close_market(DEC15)
    world.pm.close_market(DEC31)
    with pytest.raises(EngineError, match="没有可以监控的市场"):
        world.engine()


def test_market_closing_while_running(world, caplog):
    engine = world.engine()
    world.run(engine, 10)
    world.pm.close_market(DEC15)
    engine.refresh_markets()
    assert [w.active for w in engine.rules[0].watches] == [False, True]
    assert "市场「December 15, 2026」已经关闭/结算，停止监控" in caplog.text
    assert not engine.finished()

    world.run(engine, 60)
    world.spike(world.dec31, 0.87, 0.89)  # 剩下的市场照常工作
    assert len(world.run(engine, 5)) == 1


def test_resolution_jump_on_a_closing_market(world):
    """结算前最后一刻盘口被撤空：没有买盘就没有"现价"，不会对着空盘口下单。"""
    engine = world.engine()
    world.run(engine, 60)
    world.pm.set_book(world.dec15, None, 0.01, last=0.01)
    world.pm.set_book(world.dec31, None, 0.01, last=0.01)
    assert world.run(engine, 30) == []
    world.pm.close_market(DEC15)
    world.pm.close_market(DEC31)
    engine.refresh_markets()
    assert engine.finished() and world.orders() == []


# ---------------------------------------------------------------- run_forever


def scripted(world, engine, script, limit=2000):
    """让假 Polymarket 在每次盘口请求前执行 script(第几次轮询)，并保证循环一定会结束。"""
    polls = {"n": 0}

    def before_books():
        polls["n"] += 1
        if polls["n"] > limit:
            engine.stop()
        script(polls["n"])

    world.pm.before_books = before_books
    return polls


def test_run_forever_trades_and_then_exits_by_itself(world, caplog):
    caplog.set_level(logging.INFO, logger="polytrigger")
    engine = world.engine()
    polls = scripted(world, engine, lambda n: world.spike() if n == 90 else None)
    engine.run_forever()
    assert polls["n"] == 92  # 第 90 次看到暴涨，确认 2 秒后（第 92 次）下单并退出
    assert len(world.orders()) == 1
    assert caplog.text.count("还差 22.0 点") == 2  # 每 60 秒一行状态（12月15日市场）
    assert "程序退出" in caplog.text


def test_run_forever_survives_unexpected_errors(world, caplog):
    engine = world.engine()

    def script(n):
        if n in (5, 6, 7):
            raise RuntimeError("boom")
        if n == 30:
            world.spike()

    polls = scripted(world, engine, script)
    engine.run_forever()
    assert "主循环出现意外错误" in caplog.text
    assert polls["n"] == 32 and len(world.orders()) == 1


def test_run_forever_stops_when_all_markets_close(world, caplog):
    engine = world.engine()

    def script(n):
        if n == 10:
            world.pm.close_market(DEC15)
            world.pm.close_market(DEC31)

    polls = scripted(world, engine, script)
    engine.run_forever()
    assert polls["n"] < 60  # 盘口连续消失后会主动去确认市场状态，不用等 5 分钟一次的例行检查
    assert engine.finished() and world.orders() == []
    assert "市场已全部关闭" in caplog.text


def test_run_forever_backs_off_gently_during_outages(world):
    engine = world.engine()
    times = []

    def script(n):
        times.append(world.clock.now)
        if n == 5:
            world.pm.fail_books = 6
        if n == 40:
            engine.stop()

    scripted(world, engine, script)
    engine.run_forever()
    gaps = [round(b - a, 3) for a, b in zip(times, times[1:])]
    assert gaps[:4] == [1.0, 1.0, 1.0, 1.0]
    assert gaps[4:10] == [2.0, 4.0, 5.0, 5.0, 5.0, 5.0]  # 出错后放慢，但最多 5 秒就再试
    assert gaps[10:13] == [1.0, 1.0, 1.0]  # 恢复后回到正常节奏
    assert max(gaps) < engine.config.settings.max_data_gap_seconds


def test_live_mode_keeps_the_binance_connection_ready(world, caplog):
    """等待触发可能要好几天：期间定期碰一下币安，连不上就提前告警，而不是触发时才发现。"""
    caplog.set_level(logging.INFO, logger="polytrigger")
    engine = world.engine()
    pings = lambda: world.bn.paths("GET").count("/fapi/v1/time")  # noqa: E731
    assert pings() == 1  # 启动检查时校过一次时

    def script(n):
        if n == 100:
            world.bn.geo_blocked = True
        if n == 200:
            world.bn.geo_blocked = False
        if n == 300:
            world.bn.clock_skew_ms = 90_000  # 期间本机时钟漂了一分半
        if n == 400:
            world.spike()

    polls = scripted(world, engine, script)
    engine.run_forever()
    assert polls["n"] == 402 and pings() >= 12  # 约每 30 秒一次
    assert caplog.text.count("连不上币安") == 1 and "币安仍然连不上" in caplog.text
    assert caplog.text.count("币安连接恢复") == 1
    assert len(world.orders()) == 1  # 时钟漂移已被定期校时吸收，下单一次就成
    assert caplog.text.index("连不上币安") < caplog.text.index("币安连接恢复") < caplog.text.index("触发规则")


def test_dry_run_does_not_ping_binance(world):
    engine = world.engine(world.config(dry_run=True))
    before = len(world.bn.calls)
    polls = scripted(world, engine, lambda n: engine.stop() if n == 200 else None)
    engine.run_forever()
    assert polls["n"] == 200 and len(world.bn.calls) == before


def test_stop_ends_the_loop(world):
    engine = world.engine()
    polls = scripted(world, engine, lambda n: engine.stop() if n == 3 else None)
    engine.run_forever()
    assert polls["n"] == 3 and world.orders() == []
