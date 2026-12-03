"""币安下单的测试。

这台开发机连不上真正的币安（地区限制），所以这里用 fakes.FakeBinance：它按官方文档的格式
应答，并像真的一样校验签名、时间戳、数量精度、最小名义价值和持仓模式。
"""
from decimal import Decimal

import pytest
import requests

from polytrigger.binance import BinanceError, BinanceFutures, BinanceUnknown, SymbolSpec, Trader
from polytrigger.config import OrderSpec

from .conftest import FakeClock
from .fakes import FakeBinance, FakeResponse, FakeSession

ORDER = "/fapi/v1/order"


def short_predict(usdt="100", **kwargs):
    return OrderSpec(symbol="PREDICTUSDT", side="short", usdt=Decimal(usdt), **kwargs)


def make(dry_run=False, keys=True, fake=None):
    fake = fake or FakeBinance()
    client = BinanceFutures(
        "http://binance.test",
        api_key=FakeBinance.API_KEY if keys else "",
        api_secret=FakeBinance.API_SECRET if keys else "",
        session=FakeSession(fake),
    )
    clock = FakeClock()
    return fake, Trader(client, dry_run=dry_run, sleep=clock.sleep, clock=clock)


def order_posts(fake):
    return [params for method, path, params in fake.calls if method == "POST" and path == ORDER]


class Recorder:
    """记下发出去的请求，并按预设内容应答。"""

    def __init__(self, status=200, body=None):
        self.status, self.body = status, {} if body is None else body
        self.requests = []

    def request(self, method, url, headers=None, timeout=None):
        self.requests.append((method, url, dict(headers or {}), timeout))
        return FakeResponse(self.status, self.body)


# ---------------------------------------------------------------- 请求格式与签名


def test_signature_matches_binance_documented_example(monkeypatch):
    """币安文档里的签名示例：同样的密钥和参数，必须算出同样的签名。"""
    secret = "2b5eb11e18796d12d88f13dc27dbbd02c2cc51ff7059765ed9821957d82bb4d9"
    recorder = Recorder()
    client = BinanceFutures("https://fapi.binance.com", "my-key", secret, session=recorder)
    monkeypatch.setattr("polytrigger.binance.time.time", lambda: 1591702613.9435)
    client._request(
        "POST", ORDER,
        {"symbol": "BTCUSDT", "side": "BUY", "type": "LIMIT", "quantity": 1, "price": 9000, "timeInForce": "GTC"},
        signed=True,
    )
    method, url, headers, timeout = recorder.requests[0]
    assert method == "POST"
    assert url == (
        "https://fapi.binance.com/fapi/v1/order"
        "?symbol=BTCUSDT&side=BUY&type=LIMIT&quantity=1&price=9000&timeInForce=GTC"
        "&recvWindow=5000&timestamp=1591702613943"
        "&signature=3c661234138461fcc7a7d8746c6558c9842d4e10870d2ecbedf7777cad694af9"
    )
    assert headers == {"X-MBX-APIKEY": "my-key"}
    assert timeout is not None  # 没有超时的请求会把整个程序卡死


def test_public_requests_carry_no_key_or_signature():
    recorder = Recorder(body={"symbol": "PREDICTUSDT", "price": "0.1234"})
    client = BinanceFutures("https://fapi.binance.com/", "my-key", "my-secret", session=recorder)
    assert client.price("PREDICTUSDT") == Decimal("0.1234")
    _, url, headers, _ = recorder.requests[0]
    assert url == "https://fapi.binance.com/fapi/v1/ticker/price?symbol=PREDICTUSDT"
    assert headers == {}


def test_signed_request_without_keys_is_refused_locally():
    recorder = Recorder()
    client = BinanceFutures("https://fapi.binance.com", session=recorder)
    with pytest.raises(BinanceError, match="API 密钥"):
        client.hedge_mode()
    assert recorder.requests == []


def test_market_order_parameters():
    fake, trader = make()
    response = trader.client.market_order("PREDICTUSDT", "SELL", Decimal("810"), client_order_id="pt-1-1")
    assert response["status"] == "FILLED" and response["clientOrderId"] == "pt-1-1"
    params = order_posts(fake)[0]
    assert {k: v for k, v in params.items() if k not in ("timestamp", "signature")} == {
        "symbol": "PREDICTUSDT", "side": "SELL", "type": "MARKET", "quantity": "810",
        "newOrderRespType": "RESULT", "newClientOrderId": "pt-1-1", "recvWindow": "5000",
    }


def test_time_sync_measures_server_offset():
    fake, trader = make()
    fake.clock_skew_ms = 90_000
    assert abs(trader.client.sync_time() - 90_000) < 2_000
    assert trader.client.hedge_mode() is False  # 校准之后签名请求能通过时间戳检查


def test_keepalive_resyncs_clock_and_reports_problems():
    fake, trader = make()
    assert trader.keepalive() is None
    fake.clock_skew_ms = 90_000
    assert trader.keepalive() is None and trader.client.hedge_mode() is False  # 时钟已重新校准
    fake.geo_blocked = True
    assert "451" in trader.keepalive()

    recorder = Recorder(body={"serverTime": 1})
    trader.client.session = recorder
    trader.keepalive()
    assert recorder.requests[0][3] == (2.0, 3.0)  # 用短超时，不拖慢行情轮询


# ---------------------------------------------------------------- 应答分类


@pytest.mark.parametrize(
    "status, body, kind, code",
    [
        (400, {"code": -2019, "msg": "Margin is insufficient."}, BinanceError, -2019),
        (401, {"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}, BinanceError, -2015),
        (429, {"code": -1003, "msg": "Too many requests."}, BinanceError, -1003),
        (503, {"code": -1001, "msg": "Internal error; unable to process your request."}, BinanceUnknown, -1001),
        (504, "<html>gateway timeout</html>", BinanceUnknown, None),
        (200, "not json at all", BinanceUnknown, None),
    ],
)
def test_responses_are_classified(status, body, kind, code):
    client = BinanceFutures("https://fapi.binance.com", "k", "s", session=Recorder(status, body))
    with pytest.raises(BinanceError) as err:
        client.market_order("PREDICTUSDT", "SELL", Decimal("810"))
    assert type(err.value) is kind  # 4xx = 明确被拒；5xx / 看不懂的应答 = 结果未知
    assert err.value.status == status and err.value.code == code
    assert "signature" not in str(err.value) and "timestamp=" not in str(err.value)


def test_geo_block_gets_a_helpful_message():
    body = {"code": 0, "msg": "Service unavailable from a restricted location according to 'b. Eligibility'."}
    client = BinanceFutures("https://fapi.binance.com", session=Recorder(451, body))
    with pytest.raises(BinanceError) as err:
        client.symbols()
    assert err.value.status == 451 and not isinstance(err.value, BinanceUnknown)
    assert "地区" in str(err.value) and "proxy" in str(err.value)


def test_network_errors_never_leak_the_signed_url():
    class Broken:
        def request(self, method, url, headers=None, timeout=None):
            raise requests.ConnectionError("HTTPSConnectionPool: Max retries exceeded with url: " + url)

    client = BinanceFutures("https://fapi.binance.com", "my-key", "my-secret", session=Broken())
    with pytest.raises(BinanceUnknown) as err:
        client.market_order("PREDICTUSDT", "SELL", Decimal("810"))
    assert str(err.value) == "连接币安失败: ConnectionError"


# ---------------------------------------------------------------- 交易规则


def test_symbol_spec_from_exchange_info():
    fake, trader = make()
    specs = trader.client.symbols()
    predict, btc = specs["PREDICTUSDT"], specs["BTCUSDT"]
    assert (predict.step, predict.min_qty, predict.max_qty, predict.min_notional) == (1, 1, 100000, 5)
    assert predict.status == "TRADING"
    assert btc.step == Decimal("0.001") and btc.max_qty == 120 and btc.min_notional == 100
    assert predict.floor(Decimal("810.37")) == 810
    assert btc.floor(Decimal("0.0055555")) == Decimal("0.005")
    assert btc.floor(Decimal("0.0009")) == 0
    trader.client.symbols()
    assert fake.paths().count("/fapi/v1/exchangeInfo") == 1  # 有缓存，不重复请求


def test_symbol_spec_falls_back_to_lot_size():
    spec = SymbolSpec.from_api({
        "symbol": "XUSDT", "status": "TRADING",
        "filters": [{"filterType": "LOT_SIZE", "minQty": "0.1", "maxQty": "5000", "stepSize": "0.1"}],
    })
    assert (spec.step, spec.min_qty, spec.max_qty, spec.min_notional) == (Decimal("0.1"), Decimal("0.1"), 5000, 0)
    assert spec.floor(Decimal("12.345")) == Decimal("12.3")
    assert SymbolSpec.from_api({"symbol": "YUSDT"}).floor(Decimal("1.2345")) == Decimal("1.2345")


@pytest.mark.parametrize(
    "order, expected",
    [
        (short_predict("100"), "810"),  # 100 / 0.1234 = 810.37 -> 按步长 1 向下取整
        (OrderSpec("PREDICTUSDT", "long", quantity=Decimal("500.9")), "500"),
        (OrderSpec("BTCUSDT", "long", usdt=Decimal("500")), "0.005"),  # 500 / 90000.10 = 0.00555 -> 0.005
        (OrderSpec("BTCUSDT", "short", quantity=Decimal("0.0029")), "0.002"),
    ],
)
def test_order_sizing(order, expected):
    fake, trader = make()
    spec = trader.client.symbols()[order.symbol]
    quantity, notes = Trader._size(order, spec, Decimal(fake.prices[order.symbol]))
    assert quantity == Decimal(expected) and notes == []
    assert quantity % spec.step == 0


def test_order_sizing_rejects_too_small_and_clamps_too_large():
    fake, trader = make()
    specs = trader.client.symbols()
    btc_price = Decimal(fake.prices["BTCUSDT"])
    with pytest.raises(BinanceError, match="最小下单量"):
        Trader._size(OrderSpec("BTCUSDT", "long", usdt=Decimal("50")), specs["BTCUSDT"], btc_price)  # 0.0005 -> 0
    with pytest.raises(BinanceError, match="最小名义价值"):
        Trader._size(OrderSpec("BTCUSDT", "long", usdt=Decimal("120")), specs["BTCUSDT"], btc_price)  # 0.001 = 90 USDT
    with pytest.raises(BinanceError, match="最小名义价值"):
        Trader._size(short_predict("5"), specs["PREDICTUSDT"], Decimal("0.1234"))  # 取整成 40 个 = 4.94 USDT，不够 5
    with pytest.raises(BinanceError, match="现价"):
        Trader._size(short_predict("100"), specs["PREDICTUSDT"], None)

    quantity, notes = Trader._size(short_predict("20000"), specs["PREDICTUSDT"], Decimal("0.1234"))
    assert quantity == 100000 and "上限" in notes[0]  # 162074 个超过单笔市价单上限


# ---------------------------------------------------------------- 启动前检查


def test_preflight_live_sets_leverage_and_margin_type():
    fake, trader = make()
    notes = trader.preflight([short_predict(leverage=2, margin_type="ISOLATED")], apply=True)
    assert fake.leverage == {"PREDICTUSDT": 2}
    assert fake.margin_type["PREDICTUSDT"] == "ISOLATED"
    assert trader.hedge is False and "PREDICTUSDT" in trader.specs
    text = "\n".join(notes)
    assert "预计下单数量 810" in text and "单向" in text and "1000.5 USDT" in text
    assert "杠杆已设为 2x" in text and "逐仓" in text
    assert order_posts(fake) == []  # 检查阶段绝不下单


def test_preflight_tolerates_margin_type_already_set():
    fake, trader = make()
    trader.preflight([short_predict(leverage=3, margin_type="CROSSED")], apply=True)  # 账户本来就是全仓
    assert fake.margin_type["PREDICTUSDT"] == "CROSSED" and fake.leverage == {"PREDICTUSDT": 3}


def test_preflight_sets_each_symbol_once_and_leaves_unset_things_alone():
    fake, trader = make()
    orders = [short_predict(leverage=2), short_predict("50", leverage=2), OrderSpec("BTCUSDT", "long", usdt=Decimal("500"))]
    trader.preflight(orders, apply=True)
    assert fake.paths("POST") == ["/fapi/v1/leverage"]  # BTC 没写杠杆/保证金模式，就不去动账户设置
    assert fake.leverage == {"PREDICTUSDT": 2}


def test_preflight_without_apply_changes_nothing():
    """check 命令用的就是 apply=False：只读，不改账户上的任何设置。"""
    fake, trader = make()
    trader.preflight([short_predict(leverage=2, margin_type="ISOLATED")], apply=False)
    assert fake.paths("POST") == []
    assert fake.leverage == {} and fake.margin_type["PREDICTUSDT"] == "CROSSED"


def test_preflight_dry_run_never_writes_even_with_keys():
    fake, trader = make(dry_run=True)
    notes = trader.preflight([short_predict(leverage=2, margin_type="ISOLATED")], apply=True)
    assert fake.paths("POST") == []
    assert any("API 密钥有效" in n for n in notes)


def test_preflight_dry_run_works_without_keys():
    fake, trader = make(dry_run=True, keys=False)
    notes = trader.preflight([short_predict()], apply=True)
    assert any("预计下单数量 810" in n for n in notes)
    assert any("没有配置币安 API 密钥" in n for n in notes)
    assert set(fake.paths()) == {"/fapi/v1/exchangeInfo", "/fapi/v1/ticker/price"}


def test_preflight_live_requires_keys():
    fake, trader = make(keys=False)
    with pytest.raises(BinanceError, match="BINANCE_API_KEY"):
        trader.preflight([short_predict()], apply=True)


def test_preflight_live_rejects_wrong_keys():
    fake, trader = make()
    trader.client.api_secret = "wrong-secret"
    with pytest.raises(BinanceError, match="密钥检查失败") as err:
        trader.preflight([short_predict()], apply=True)
    assert err.value.code == -1022
    assert fake.paths("POST") == []

    fake, trader = make(dry_run=True)
    trader.client.api_key = "wrong-key"
    notes = trader.preflight([short_predict()], apply=True)  # 模拟模式只提示，不中断
    assert any("密钥检查失败" in n and "-2015" in n for n in notes)


def test_preflight_unknown_symbol_suggests_similar_ones():
    fake, trader = make(dry_run=True, keys=False)
    with pytest.raises(BinanceError) as err:
        trader.preflight([OrderSpec("PREDUSDT", "short", usdt=Decimal("100"))], apply=True)
    assert "没有 PREDUSDT" in str(err.value) and "PREDICTUSDT" in str(err.value)


def test_preflight_rejects_symbol_that_is_not_trading():
    fake, trader = make()
    fake.symbols["PREDICTUSDT"]["status"] = "SETTLING"
    with pytest.raises(BinanceError, match="SETTLING"):
        trader.preflight([short_predict()], apply=True)


def test_preflight_leverage_above_exchange_limit_fails_at_startup():
    """PREDICTUSDT 盘前合约最高 5 倍：配置成 10 倍要在启动时就报错，而不是等到触发那一刻。"""
    fake, trader = make()
    with pytest.raises(BinanceError) as err:
        trader.preflight([short_predict(leverage=10)], apply=True)
    assert err.value.code == -4028


def test_preflight_order_too_small_fails_live_but_only_warns_in_dry_run():
    fake, trader = make()
    with pytest.raises(BinanceError, match="最小名义价值"):
        trader.preflight([short_predict("3")], apply=True)
    fake, trader = make(dry_run=True)
    assert any("最小名义价值" in n for n in trader.preflight([short_predict("3")], apply=True))


def test_preflight_warns_when_margin_exceeds_balance():
    fake, trader = make()
    notes = trader.preflight([short_predict("5000", leverage=2)], apply=False)  # 需要 2500，账户只有 1000.5
    assert any("超过了可用余额" in n and "2500" in n for n in notes)
    notes = trader.preflight([short_predict("1500", leverage=2)], apply=False)  # 需要 750，够
    assert not any("超过了可用余额" in n for n in notes)


def test_preflight_geo_block_stops_live_but_not_dry_run():
    fake, trader = make()
    fake.geo_blocked = True
    with pytest.raises(BinanceError) as err:
        trader.preflight([short_predict()], apply=True)
    assert err.value.status == 451

    fake, trader = make(dry_run=True)
    fake.geo_blocked = True
    notes = trader.preflight([short_predict()], apply=True)
    assert len(notes) == 1 and "451" in notes[0] and "模拟模式下继续运行" in notes[0]
    result = trader.execute(short_predict())  # 之后触发时照样能给出模拟结果
    assert result.ok and result.dry_run and result.quantity == "" and "无法估算数量" in result.notes[0]


# ---------------------------------------------------------------- 下单


def test_short_in_one_way_mode():
    fake, trader = make()
    trader.preflight([short_predict(leverage=2)], apply=True)
    result = trader.execute(short_predict(leverage=2))
    assert result.ok and not result.dry_run and result.error == ""
    assert (result.quantity, result.ref_price, result.status) == ("810", "0.1234", "FILLED")
    assert (result.executed_qty, result.avg_price) == ("810", "0.1234")
    assert result.order_id == "1001" and result.client_order_id.startswith("pt-")
    (params,) = order_posts(fake)
    assert (params["symbol"], params["side"], params["type"], params["quantity"]) == ("PREDICTUSDT", "SELL", "MARKET", "810")
    assert "positionSide" not in params and "reduceOnly" not in params and "price" not in params
    assert params["newClientOrderId"] == result.client_order_id
    assert list(fake.orders) == [result.client_order_id]


def test_long_in_one_way_mode():
    fake, trader = make()
    order = OrderSpec("BTCUSDT", "long", usdt=Decimal("500"))
    trader.preflight([order], apply=True)
    result = trader.execute(order)
    (params,) = order_posts(fake)
    assert result.ok and (params["side"], params["quantity"]) == ("BUY", "0.005")
    assert "positionSide" not in params


def test_hedge_mode_sends_position_side():
    fake, trader = make()
    fake.hedge = True
    short, long = short_predict(), OrderSpec("BTCUSDT", "long", usdt=Decimal("500"))
    notes = trader.preflight([short, long], apply=True)
    assert any("双向" in n for n in notes)
    assert trader.execute(short).ok and trader.execute(long).ok
    first, second = order_posts(fake)
    assert (first["side"], first["positionSide"]) == ("SELL", "SHORT")  # 开空
    assert (second["side"], second["positionSide"]) == ("BUY", "LONG")  # 开多


def test_quantity_mode_skips_the_price_request():
    fake, trader = make()
    order = OrderSpec("PREDICTUSDT", "short", quantity=Decimal("500"))
    trader.preflight([order], apply=True)
    before = fake.paths().count("/fapi/v1/ticker/price")
    result = trader.execute(order)
    assert result.ok and result.quantity == "500" and result.ref_price == ""
    assert fake.paths().count("/fapi/v1/ticker/price") == before  # 触发后直接下单，不多绕一次
    assert order_posts(fake)[0]["quantity"] == "500"


def test_each_order_gets_its_own_client_order_id():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    ids = {trader.execute(short_predict()).client_order_id for _ in range(3)}
    assert len(ids) == 3 and len(fake.orders) == 3


def test_execute_works_without_preflight():
    fake, trader = make()
    result = trader.execute(short_predict())
    assert result.ok and result.quantity == "810" and len(fake.orders) == 1


def test_exchange_rejection_is_reported_not_raised():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["margin"]
    result = trader.execute(short_predict())
    assert not result.ok and "-2019" in result.error and "Margin is insufficient" in result.error
    assert fake.orders == {} and len(order_posts(fake)) == 1  # 明确被拒就不再重发


def test_order_below_min_notional_is_caught_before_sending():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    result = trader.execute(short_predict("3"))  # 24 个 = 2.96 USDT，不到最小名义价值 5 USDT
    assert not result.ok and "最小名义价值" in result.error
    assert order_posts(fake) == []


def test_unexpected_exception_is_contained(monkeypatch):
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    monkeypatch.setattr(trader.client, "price", lambda symbol: 1 / 0)
    result = trader.execute(short_predict())
    assert not result.ok and result.error == "意外错误: ZeroDivisionError"


def test_dry_run_sizes_the_order_but_sends_nothing():
    fake, trader = make(dry_run=True)
    trader.preflight([short_predict(leverage=2)], apply=True)
    result = trader.execute(short_predict(leverage=2))
    assert result.ok and result.dry_run
    assert (result.quantity, result.ref_price) == ("810", "0.1234")
    assert result.order_id == "" and result.client_order_id == ""
    assert fake.paths("POST") == [] and fake.orders == {}
    assert result.to_dict() == {
        "symbol": "PREDICTUSDT", "side": "short", "ok": True, "dry_run": True, "quantity": "810", "ref_price": "0.1234",
    }


def test_test_order_validates_without_trading():
    for dry_run in (True, False):  # check --test-order 在模拟模式下也能用
        fake, trader = make(dry_run=dry_run)
        trader.preflight([short_predict()], apply=False)
        result = trader.execute(short_predict(), test=True)
        assert result.ok and not result.dry_run and result.status == "TEST_OK" and result.quantity == "810"
        assert fake.paths("POST") == ["/fapi/v1/order/test"]
        assert fake.orders == {} and len(fake.test_orders) == 1


def test_test_order_reports_missing_keys():
    fake, trader = make(dry_run=True, keys=False)
    trader.preflight([short_predict()], apply=False)
    result = trader.execute(short_predict(), test=True)
    assert not result.ok and "API 密钥" in result.error


# ---------------------------------------------------------------- 出问题时：宁可不下，不能下两遍


def test_clock_drift_is_resynced_and_order_retried():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.clock_skew_ms = 120_000  # 启动后本机时钟慢了两分钟
    result = trader.execute(short_predict())
    assert result.ok and len(fake.orders) == 1
    assert len(order_posts(fake)) == 2  # 第一次被 -1021 拒绝，校时后重发成功


def test_repeated_timestamp_errors_give_up():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["bad_timestamp", "bad_timestamp"]
    result = trader.execute(short_predict())
    assert not result.ok and "-1021" in result.error
    assert fake.orders == {} and len(order_posts(fake)) == 2  # 只校时重试一次，不无限循环


def test_position_mode_changed_after_startup():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.hedge = True  # 启动后用户在币安 App 里改成了双向持仓
    result = trader.execute(short_predict())
    assert result.ok and len(fake.orders) == 1
    first, second = order_posts(fake)
    assert "positionSide" not in first and second["positionSide"] == "SHORT"
    assert first["newClientOrderId"] == second["newClientOrderId"]


def test_lost_reply_is_recovered_by_lookup_without_a_second_order():
    """订单已经进了币安，但回应丢了：必须按自定义订单号查回来，绝不能再下一笔。"""
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["lost_reply"]
    result = trader.execute(short_predict())
    assert result.ok and result.status == "FILLED" and result.executed_qty == "810"
    assert len(order_posts(fake)) == 1 and len(fake.orders) == 1
    assert fake.paths("GET").count(ORDER) == 1


def test_order_that_never_arrived_is_resent_once_confirmed_missing():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["down"]
    result = trader.execute(short_predict())
    assert result.ok and len(fake.orders) == 1
    assert len(order_posts(fake)) == 2
    assert fake.paths("GET").count(ORDER) == 2  # 连续两次查不到才认定没下进去
    first, second = order_posts(fake)
    assert first["newClientOrderId"] == second["newClientOrderId"]  # 重发用同一个订单号


def test_order_visible_only_on_second_lookup_is_not_duplicated():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["lost_reply"]
    fake.lookup_script = ["not_yet"]  # 刚下的单第一次查还查不到
    result = trader.execute(short_predict())
    assert result.ok and result.status == "FILLED"
    assert len(order_posts(fake)) == 1 and len(fake.orders) == 1


def test_unknown_outcome_with_lookup_unavailable_does_not_resend():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["lost_reply"]
    fake.lookup_script = ["down"] * 10
    result = trader.execute(short_predict())
    assert not result.ok and "检查持仓" in result.error
    assert len(order_posts(fake)) == 1  # 不确定有没有下进去时，绝不重发
    assert len(fake.orders) == 1  # 这笔其实已经成交，所以错误信息让用户去币安确认


def test_lookup_recovers_after_brief_outage():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["lost_reply"]
    fake.lookup_script = ["down", "down"]
    result = trader.execute(short_predict())
    assert result.ok and len(order_posts(fake)) == 1 and len(fake.orders) == 1


def test_exchange_down_throughout_gives_up_without_an_order():
    fake, trader = make()
    trader.preflight([short_predict()], apply=True)
    fake.script = ["down"] * 10
    result = trader.execute(short_predict())
    assert not result.ok and "放弃重试" in result.error
    assert fake.orders == {} and len(order_posts(fake)) == 3  # 首发 + 最多重发两次


def test_retries_stop_at_the_deadline():
    fake = FakeBinance()
    client = BinanceFutures("http://binance.test", FakeBinance.API_KEY, FakeBinance.API_SECRET, session=FakeSession(fake))
    clock = FakeClock()
    trader = Trader(client, dry_run=False, sleep=lambda seconds: clock.advance(seconds * 20), clock=clock)
    trader.preflight([short_predict()], apply=True)
    fake.script = ["down"] * 10
    result = trader.execute(short_predict())  # 每次等待都很慢：15 秒的期限一到就放弃
    assert not result.ok and fake.orders == {}
    assert len(order_posts(fake)) == 1


def test_test_order_is_never_resent():
    fake, trader = make()
    order = OrderSpec("PREDICTUSDT", "short", quantity=Decimal("500"))
    trader.preflight([order], apply=False)
    trader.client.session = Recorder(503, {"code": -1001, "msg": "down"})
    result = trader.execute(order, test=True)
    assert not result.ok and "503" in result.error
    assert [url.split("?")[0] for _, url, _, _ in trader.client.session.requests] == ["http://binance.test/fapi/v1/order/test"]
