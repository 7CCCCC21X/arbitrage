"""命令行的测试：程序走真实的 HTTP 网络栈，对面是本机起的假 Polymarket 和假币安。"""
import json
import os
import threading
from contextlib import contextmanager

import pytest

from polytrigger.cli import main

from .fakes import FakeBinance, FakePolymarket, serve

EVENT_URL = "https://polymarket.com/zh/event/will-predictfun-launch-a-token-by"
DEC15, DEC31 = "December 15, 2026", "December 31, 2026"

CONFIG = """
settings:
  dry_run: {dry_run}
  poll_interval: 0.2
  heartbeat_seconds: 0.5
polymarket:
  gamma_url: {pm_url}
  clob_url: {pm_url}/
binance:
  base_url: {bn_url}
rules:
  - name: predict-tge
    markets:
      - url: https://polymarket.com/zh/event/will-predictfun-launch-a-token-by
        match: ["December 15, 2026", "December 31, 2026"]
        outcome: Yes
    trigger:
      direction: up
      points: 20
      window_seconds: 300
      confirm_seconds: 0.4
    orders:
      - symbol: PREDICTUSDT
        side: short
        usdt: 100
        leverage: 2
"""


class Setup:
    def __init__(self, tmp_path, pm, bn, pm_url, bn_url):
        self.dir, self.pm, self.bn, self.pm_url, self.bn_url = tmp_path, pm, bn, pm_url, bn_url
        self.config_path = str(tmp_path / "config.yaml")
        self.state_path = str(tmp_path / "state.json")
        self.log_path = str(tmp_path / "logs" / "bot.log")
        self.write_config()

    def write_config(self, dry_run=False, text=None):
        text = text or CONFIG.format(dry_run="true" if dry_run else "false", pm_url=self.pm_url, bn_url=self.bn_url)
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write(text)

    def write_env(self, key=FakeBinance.API_KEY, secret=FakeBinance.API_SECRET):
        with open(str(self.dir / ".env"), "w", encoding="utf-8") as f:
            f.write("BINANCE_API_KEY=%s\nBINANCE_API_SECRET=%s\n" % (key, secret))

    def cli(self, *args):
        return main(["-c", self.config_path] + list(args))

    def run_in_background(self, *args, timeout=30.0):
        """run 命令会一直循环到规则触发完，放到线程里跑并限时，出 bug 时测试失败而不是卡死。"""
        box = {}
        thread = threading.Thread(target=lambda: box.update(code=self.cli(*args)), daemon=True)
        thread.start()
        thread.join(timeout)
        assert not thread.is_alive(), "run 命令没有在 %s 秒内自行结束" % timeout
        return box["code"]

    def spike_at_poll(self, number):
        polls = {"n": 0}

        def before_books():
            polls["n"] += 1
            if polls["n"] == number:
                self.pm.set_book(self.pm.token(DEC15), 0.50, 0.54)

        self.pm.before_books = before_books
        return polls

    def orders(self):
        return [params for method, path, params in self.bn.calls if method == "POST" and path == "/fapi/v1/order"]

    def saved(self):
        with open(self.state_path, "r", encoding="utf-8") as f:
            return json.load(f)["rules"]


@contextmanager
def setup_world(gamma_event, tmp_path):
    pm, bn = FakePolymarket(gamma_event), FakeBinance()
    pm.set_book(pm.token(DEC15), 0.26, 0.30)
    pm.set_book(pm.token(DEC15, "No"), 0.70, 0.74)
    pm.set_book(pm.token(DEC31), 0.646, 0.665)
    with serve(pm) as pm_url, serve(bn) as bn_url:
        yield Setup(tmp_path, pm, bn, pm_url, bn_url)


@pytest.fixture
def setup(gamma_event, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with setup_world(gamma_event, tmp_path) as world:
        yield world


# ---------------------------------------------------------------- check


def test_check_shows_plan_and_changes_nothing(setup, capsys):
    setup.write_env()
    assert setup.cli("check") == 0
    out = capsys.readouterr().out
    assert "格式正确" in out and "【实盘模式】" in out
    assert "规则 predict-tge：300 秒内上涨 ≥ 20 点 → 做空 PREDICTUSDT 名义 100 USDT（2x）" in out
    assert "December 15, 2026 [Yes]  买一 26.0% 卖一 30.0% 显示概率 28.0% | 触发线 48.0%" in out
    assert "December 31, 2026 [Yes]" in out and "还差 20.9 点" in out
    assert "预计下单数量 810" in out and "API 密钥有效" in out and "可用余额: 1000.5 USDT" in out
    assert setup.bn.paths("POST") == []  # check 是只读的：不下单、不改杠杆
    assert not os.path.exists(setup.state_path) and not os.path.exists(setup.log_path)
    assert FakeBinance.API_SECRET not in out and "signature" not in out


def test_check_in_dry_run_needs_no_keys(setup, capsys):
    setup.write_config(dry_run=True)
    assert setup.cli("check") == 0
    out = capsys.readouterr().out
    assert "【模拟模式】" in out and "没有配置币安 API 密钥：模拟模式不需要" in out
    assert all(path in ("/fapi/v1/exchangeInfo", "/fapi/v1/ticker/price") for path in setup.bn.paths())


def test_check_live_without_keys_fails_with_instructions(setup, capsys):
    assert setup.cli("check") == 1
    out = capsys.readouterr().out
    assert "实盘模式需要币安 API 密钥" in out and ".env" in out


def test_check_test_order_validates_keys_and_parameters(setup, capsys, monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", FakeBinance.API_KEY)  # 也可以不用 .env，直接用环境变量
    monkeypatch.setenv("BINANCE_API_SECRET", FakeBinance.API_SECRET)
    assert setup.cli("check", "--test-order") == 0
    out = capsys.readouterr().out
    assert "测试通过: 做空 PREDICTUSDT 数量 810" in out
    assert setup.bn.paths("POST") == ["/fapi/v1/order/test"] and setup.bn.orders == {}
    (params,) = setup.bn.test_orders
    assert (params["symbol"], params["side"], params["quantity"]) == ("PREDICTUSDT", "SELL", "810")


def test_check_test_order_reports_wrong_secret(setup, capsys):
    setup.write_config(dry_run=True)
    setup.write_env(secret="wrong")
    assert setup.cli("check", "--test-order") == 1
    out = capsys.readouterr().out
    assert "密钥检查失败" in out and "测试失败" in out and "-1022" in out


def test_check_warns_when_trigger_is_out_of_reach(setup, capsys):
    setup.pm.set_book(setup.pm.token(DEC31), 0.90, 0.92)  # 已经 91%，再涨 20 点就超过 100% 了
    setup.write_config(dry_run=True)
    assert setup.cli("check") == 0
    assert "这个市场眼下不可能触发" in capsys.readouterr().out


def test_config_mistakes_are_reported_with_location(setup, capsys):
    setup.write_config(text=CONFIG.format(dry_run="true", pm_url=setup.pm_url, bn_url=setup.bn_url).replace("points:", "pionts:"))
    assert setup.cli("check") == 1
    out = capsys.readouterr().out
    assert "rules[0].trigger" in out and "pionts" in out
    assert setup.pm.calls == [] and setup.bn.calls == []  # 配置有错就什么都不做

    assert main(["-c", str(setup.dir / "missing.yaml"), "run"]) == 1
    assert "找不到配置文件" in capsys.readouterr().out


def test_unreachable_polymarket_is_a_clean_error(setup, capsys):
    text = CONFIG.format(dry_run="true", pm_url="http://127.0.0.1:9", bn_url=setup.bn_url)
    setup.write_config(text=text)
    assert setup.cli("check") == 1
    out = capsys.readouterr().out
    assert "连接 Polymarket 失败" in out and "Traceback" not in out


# ---------------------------------------------------------------- run


def test_run_live_end_to_end(setup, capsys):
    setup.write_env()
    polls = setup.spike_at_poll(4)
    assert setup.run_in_background("run") == 0

    (order,) = setup.orders()
    assert (order["symbol"], order["side"], order["type"], order["quantity"]) == ("PREDICTUSDT", "SELL", "MARKET", "810")
    assert "positionSide" not in order
    assert setup.bn.leverage == {"PREDICTUSDT": 2}
    assert 5 <= polls["n"] <= 12  # 看到暴涨后约 0.4 秒确认、下单、退出

    saved = setup.saved()["predict-tge"]
    assert saved["fired_count"] == 1 and saved["history"][0]["status"] == "done"
    assert saved["history"][0]["orders"][0]["status"] == "FILLED"

    out = capsys.readouterr().out
    with open(setup.log_path, "r", encoding="utf-8") as f:
        logged = f.read()
    for text in (out, logged):
        assert "【实盘模式】" in text and "触发规则 predict-tge（实盘）" in text
        assert "已下单: 做空 PREDICTUSDT，数量 810，成交 810，均价 0.1234，状态 FILLED" in text
        assert "还差 22.0 点" in text  # 心跳状态行
        assert FakeBinance.API_SECRET not in text and "signature" not in text

    # 再启动一次：同一条规则不会重复下单
    assert setup.run_in_background("run") == 1
    assert "没有可以监控的市场" in capsys.readouterr().out
    assert len(setup.orders()) == 1

    # reset 之后才会重新监控
    assert setup.cli("reset", "predict-tge") == 0
    assert "已清除触发记录: predict-tge" in capsys.readouterr().out
    assert setup.saved() == {}
    assert setup.cli("reset", "predict-tge") == 0
    assert "还没触发过" in capsys.readouterr().out


def test_run_dry_run_flag_overrides_live_config(setup, capsys):
    setup.write_env()
    setup.spike_at_poll(3)
    assert setup.run_in_background("run", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "【模拟模式】" in out and "[模拟] 本应做空 PREDICTUSDT，数量 810，参考价 0.1234" in out
    assert setup.bn.paths("POST") == [] and setup.orders() == []
    assert not os.path.exists(setup.state_path)


def test_run_with_dry_run_config_needs_no_keys(setup, capsys):
    setup.write_config(dry_run=True)
    setup.spike_at_poll(3)
    assert setup.run_in_background("run") == 0
    assert "触发规则 predict-tge（模拟）" in capsys.readouterr().out
    assert setup.orders() == []


def test_run_live_without_keys_refuses_to_start(setup, capsys):
    assert setup.run_in_background("run") == 1
    assert "实盘模式需要币安 API 密钥" in capsys.readouterr().out
    assert setup.pm.calls.count(("POST", "/books")) == 0


def test_corrupt_state_file_stops_live_run(setup, capsys):
    setup.write_env()
    with open(setup.state_path, "w", encoding="utf-8") as f:
        f.write("{ not json")
    assert setup.run_in_background("run") == 1  # 不知道哪些规则触发过，就不能冒险下单
    assert "状态文件" in capsys.readouterr().out and setup.orders() == []


# ---------------------------------------------------------------- markets / 其他


def test_markets_lists_sub_markets_with_prices(setup, capsys):
    assert setup.cli("markets", EVENT_URL) == 0
    out = capsys.readouterr().out
    assert "共 12 个子市场" in out
    assert '[交易中] "December 15, 2026"   Yes 28.0% / No 72.0%' in out
    assert '[交易中] "December 31, 2026"   Yes 65.5% / No --' in out
    assert '[已关闭] "November 30, 2026"' in out
    assert out.index("[交易中]") < out.index("[已关闭]")  # 还能交易的排在前面


def test_markets_accepts_single_market_and_reports_unknown(setup, capsys):
    assert setup.cli("markets", "will-predictfun-launch-a-token-by-december-31-2026") == 0
    out = capsys.readouterr().out
    assert "共 1 个子市场" in out and "December 31, 2026" in out
    assert setup.cli("markets", "https://polymarket.com/event/no-such-event") == 1
    assert "找不到" in capsys.readouterr().out
    assert setup.cli("markets", "not a link") == 1


def test_options_can_follow_the_command(setup, capsys):
    setup.write_config(dry_run=True)
    assert main(["check", "-c", setup.config_path]) == 0
    assert "格式正确" in capsys.readouterr().out


def test_no_command_prints_help(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "run" in out and "check" in out and "markets" in out and "reset" in out


def test_reset_everything(setup, capsys):
    with open(setup.state_path, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "rules": {"a": {"fired_count": 1}, "b": {"fired_count": 2}}}, f)
    assert setup.cli("reset") == 0
    assert "已清除触发记录: a、b" in capsys.readouterr().out and setup.saved() == {}
    assert setup.cli("reset") == 0
    assert "没有需要清除的触发记录" in capsys.readouterr().out
