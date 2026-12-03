"""配置解析的测试。"""
import copy
import os
from decimal import Decimal

import pytest
import yaml

from polytrigger.config import ConfigError, load_config, load_env_file, normalize_symbol, parse_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BASE = {
    "rules": [
        {
            "name": "r1",
            "markets": [{"url": "https://polymarket.com/event/some-event", "match": ["A"]}],
            "trigger": {"points": 20},
            "orders": [{"symbol": "PREDICTUSDT", "side": "short", "usdt": 100}],
        }
    ]
}


def variant(**changes):
    """在 BASE 的第一条规则上改几个字段。键用 a.b.c 的形式表示嵌套位置。"""
    raw = copy.deepcopy(BASE)
    for path, value in changes.items():
        node = raw["rules"][0]
        parts = path.split("__")
        for part in parts[:-1]:
            node = node[int(part)] if part.isdigit() else node[part]
        last = parts[-1]
        if value is None:
            node.pop(last, None)
        else:
            node[int(last) if last.isdigit() else last] = value
    return raw


# ---------------------------------------------------------------- 仓库里自带的配置


def test_shipped_config_is_valid_and_matches_the_request():
    config = load_config(os.path.join(ROOT, "config.yaml"))
    assert config.settings.dry_run is True, "自带配置必须默认是模拟模式"
    assert len(config.rules) == 1
    rule = config.rules[0]
    assert rule.name == "predict-tge" and rule.enabled and rule.max_triggers == 1
    assert rule.markets[0].url.endswith("/event/will-predictfun-launch-a-token-by")
    assert rule.markets[0].match == ["December 15, 2026", "December 31, 2026"]
    assert rule.markets[0].outcome == "Yes"
    assert rule.trigger.direction == "up" and rule.trigger.points == 20
    assert rule.trigger.threshold == pytest.approx(0.20)
    assert rule.trigger.price_mode == "strict"
    order = rule.orders[0]
    assert (order.symbol, order.side) == ("PREDICTUSDT", "short")
    assert order.usdt == Decimal("100") and order.quantity is None
    assert order.leverage is not None and order.leverage <= 5  # 盘前合约最高 5 倍
    assert config.binance.url == "https://fapi.binance.com"
    assert config.settings.state_file == os.path.join(ROOT, "state.json")


def test_template_in_shipped_config_is_valid_too():
    """config.yaml 末尾注释里的模板，去掉注释后也必须能直接用。"""
    with open(os.path.join(ROOT, "config.yaml"), "r", encoding="utf-8") as f:
        text = f.read()
    start = text.index("#  - name: my-rule")
    template = "\n".join(line[2:] if line.startswith("# ") else line.lstrip("#") for line in text[start:].splitlines())
    rules = yaml.safe_load(template)
    config = parse_config({"rules": rules})
    rule = config.rules[0]
    assert rule.trigger.direction == "down" and rule.trigger.points == 15
    assert (rule.orders[0].symbol, rule.orders[0].side, rule.orders[0].leverage) == ("BTCUSDT", "long", 3)
    assert rule.markets[0].outcome == "Yes"


# ---------------------------------------------------------------- 默认值与规范化


def test_defaults():
    config = parse_config(copy.deepcopy(BASE))
    rule = config.rules[0]
    trigger = rule.trigger
    assert config.settings.dry_run is True
    assert trigger.direction == "up" and trigger.window_seconds == 300 and trigger.confirm_seconds == 2
    assert trigger.price_mode == "strict"
    assert trigger.normal_points == 10 and trigger.normal_seconds == 3600  # 默认是 points 的一半
    assert rule.markets[0].outcome == "Yes" and rule.max_triggers == 1
    assert rule.orders[0].leverage is None and rule.orders[0].margin_type is None


def test_normal_seconds_follows_a_long_window():
    config = parse_config(variant(trigger={"points": 20, "window_seconds": 7200}))
    assert config.rules[0].trigger.normal_seconds == 7200


def test_unquoted_yaml_yes_no_is_restored():
    """YAML 会把不带引号的 Yes / No 读成布尔值。"""
    raw = yaml.safe_load(
        """
rules:
  - name: r1
    markets:
      - url: some-event
        outcome: No
    trigger: {points: 20}
    orders: [{symbol: btc/usdt, side: 做多, quantity: 0.01, margin_type: 逐仓}]
"""
    )
    config = parse_config(raw)
    assert config.rules[0].markets[0].outcome == "No"
    order = config.rules[0].orders[0]
    assert (order.symbol, order.side, order.margin_type) == ("BTCUSDT", "long", "ISOLATED")
    assert order.quantity == Decimal("0.01") and order.usdt is None


def test_market_can_be_a_bare_url_string():
    config = parse_config(variant(markets=["https://polymarket.com/event/x"]))
    assert config.rules[0].markets[0].url == "https://polymarket.com/event/x"
    assert config.rules[0].markets[0].match == []


def test_aliases():
    config = parse_config(variant(trigger={"points": 15, "direction": "下跌"}, orders__0__side="做空"))
    assert config.rules[0].trigger.direction == "down"
    assert config.rules[0].orders[0].side == "short"
    assert normalize_symbol(" predict-usdt ") == "PREDICTUSDT"


def test_paths_are_relative_to_the_config_file(tmp_path):
    path = tmp_path / "sub" / "my.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(BASE), encoding="utf-8")
    config = load_config(str(path))
    assert config.settings.state_file == str(tmp_path / "sub" / "state.json")
    assert config.settings.log_file == str(tmp_path / "sub" / "logs" / "bot.log")


def test_testnet_url():
    raw = copy.deepcopy(BASE)
    raw["binance"] = {"testnet": True}
    assert parse_config(raw).binance.url == "https://demo-fapi.binance.com"
    raw["binance"] = {"base_url": "http://127.0.0.1:9/"}
    assert parse_config(raw).binance.url == "http://127.0.0.1:9"


# ---------------------------------------------------------------- 该报错的配置


@pytest.mark.parametrize(
    "raw, fragment",
    [
        (variant(trigger={"points": 20, "windw_seconds": 60}), "windw_seconds"),  # 拼错的键
        (variant(typo=1), "typo"),
        (variant(trigger={}), "trigger.points: 必须填写"),
        (variant(trigger={"pionts": 20}), "是不是把 points 拼错了"),
        (variant(orders__0__symbol=None, orders__0__symbl="PREDICTUSDT"), "是不是把 symbol 拼错了"),
        (variant(trigger={"points": 0}), "points"),
        (variant(trigger={"points": 120}), "points"),
        (variant(trigger={"points": "20"}), "points"),
        (variant(trigger={"points": True}), "points"),
        (variant(trigger={"points": 20, "direction": "sideways"}), "direction"),
        (variant(trigger={"points": 20, "price_mode": "fast"}), "price_mode"),
        (variant(trigger={"points": 20, "window_seconds": 10, "confirm_seconds": 10}), "confirm_seconds"),
        (variant(trigger={"points": 20, "normal_points": 30}), "normal_points"),
        (variant(trigger={"points": 20, "normal_seconds": 60}), "normal_seconds"),
        (variant(orders__0__quantity=5), "只能填一个"),
        (variant(orders__0__usdt=None), "只能填一个"),
        (variant(orders__0__usdt=0), "usdt"),
        (variant(orders__0__usdt=-5), "usdt"),
        (variant(orders__0__side="hold"), "side"),
        (variant(orders__0__symbol="!!"), "symbol"),
        (variant(orders__0__leverage=0), "leverage"),
        (variant(orders__0__leverage=2.5), "leverage"),
        (variant(orders__0__margin_type="half"), "margin_type"),
        (variant(orders=[]), "orders"),
        (variant(markets=[]), "markets"),
        (variant(markets=[{"match": ["A"]}]), "url"),
        (variant(name="has space"), "name"),
        (variant(max_triggers=0), "max_triggers"),
        (variant(enabled="yes"), "enabled"),
        ({"rules": []}, "rules"),
        ({}, "rules"),
        ({"rules": BASE["rules"], "setings": {}}, "setings"),
        ({"rules": BASE["rules"], "settings": {"poll_interval": 0.01}}, "poll_interval"),
        ({"rules": BASE["rules"], "settings": {"dry_run": "false"}}, "dry_run"),
    ],
)
def test_invalid_configs_are_rejected(raw, fragment):
    with pytest.raises(ConfigError) as err:
        parse_config(raw)
    assert fragment in str(err.value)


def test_api_keys_in_config_file_are_refused():
    raw = copy.deepcopy(BASE)
    raw["binance"] = {"api_key": "abc", "api_secret": "def"}
    with pytest.raises(ConfigError, match=".env"):
        parse_config(raw)


def test_duplicate_rule_names_are_rejected():
    raw = {"rules": [copy.deepcopy(BASE["rules"][0]), copy.deepcopy(BASE["rules"][0])]}
    with pytest.raises(ConfigError, match="重复"):
        parse_config(raw)


def test_conflicting_leverage_for_one_symbol_is_rejected():
    first, second = copy.deepcopy(BASE["rules"][0]), copy.deepcopy(BASE["rules"][0])
    second["name"] = "r2"
    first["orders"][0]["leverage"] = 2
    second["orders"][0]["leverage"] = 5
    with pytest.raises(ConfigError, match="杠杆"):
        parse_config({"rules": [first, second]})
    second["enabled"] = False  # 停用的规则不参与冲突检查
    assert len(parse_config({"rules": [first, second]}).active_rules) == 1


def test_missing_and_broken_files(tmp_path):
    with pytest.raises(ConfigError, match="找不到"):
        load_config(str(tmp_path / "nope.yaml"))
    broken = tmp_path / "broken.yaml"
    broken.write_text("rules: [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML"):
        load_config(str(broken))
    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="空"):
        load_config(str(empty))


# ---------------------------------------------------------------- .env


def test_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# 注释\nBINANCE_API_KEY=abc123\nexport BINANCE_API_SECRET='quoted value'\nEMPTY=\nNOT A LINE\nEXISTING=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EXISTING", "from-shell")
    monkeypatch.delenv("EMPTY", raising=False)
    assert load_env_file(str(env)) is True
    assert os.environ["BINANCE_API_KEY"] == "abc123"
    assert os.environ["BINANCE_API_SECRET"] == "quoted value"
    assert os.environ["EXISTING"] == "from-shell"  # 已有的环境变量不被覆盖
    assert load_env_file(str(tmp_path / "missing.env")) is False
    monkeypatch.delenv("EMPTY", raising=False)
