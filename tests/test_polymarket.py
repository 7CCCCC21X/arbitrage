"""Polymarket 行情解析的测试。fixtures 里是 2026-12-03 从真实接口抓下来的数据。"""
import pytest

from polytrigger.polymarket import (
    Book,
    PolymarketClient,
    PolymarketError,
    Quote,
    make_quote,
    market_from_gamma,
    needs_last_trade,
    parse_market_ref,
    select_markets,
)

from .conftest import load_fixture
from .fakes import FakePolymarket, FakeSession

DEC15_YES = "103978162052031907607773207026641150246738190652397144361847468218736768844539"
DEC15_NO = "3131124819761391765952913475606904541303032771185491485729755464108030268567"
DEC31_YES = "114601905620399478366872883723128209209706772729401525531940325145395181519141"
SLUG = "will-predictfun-launch-a-token-by"


def markets_from(gamma_event):
    return [market_from_gamma(m, SLUG) for m in gamma_event[0]["markets"]]


def client_for(fake):
    return PolymarketClient(FakeSession(fake), "http://gamma.test", "http://clob.test")


# ---------------------------------------------------------------- 链接解析


@pytest.mark.parametrize(
    "ref, expected",
    [
        ("https://polymarket.com/zh/event/will-predictfun-launch-a-token-by", (SLUG, None, None)),
        ("https://polymarket.com/event/will-predictfun-launch-a-token-by", (SLUG, None, None)),
        ("https://polymarket.com/event/will-predictfun-launch-a-token-by/", (SLUG, None, None)),
        ("https://polymarket.com/zh/event/will-predictfun-launch-a-token-by?tid=123#x", (SLUG, None, None)),
        ("polymarket.com/event/abc/abc-december-31", ("abc", "abc-december-31", None)),
        ("https://polymarket.com/market/some-market-slug", (None, "some-market-slug", None)),
        ("  will-predictfun-launch-a-token-by  ", (None, None, SLUG)),
    ],
)
def test_parse_market_ref(ref, expected):
    assert parse_market_ref(ref) == expected


@pytest.mark.parametrize("ref", ["https://polymarket.com/", "https://polymarket.com/zh", "two words", "a/b"])
def test_parse_market_ref_rejects_garbage(ref):
    with pytest.raises(PolymarketError):
        parse_market_ref(ref)


# ---------------------------------------------------------------- 市场资料


def test_gamma_markets_parse(gamma_event):
    markets = markets_from(gamma_event)
    assert len(markets) == 12
    assert sorted(m.title for m in markets if m.is_open) == [
        "December 15, 2026", "December 31, 2026", "December 31, 2027",
        "June 30, 2027", "March 31, 2027", "September 30, 2027",
    ]
    dec15 = next(m for m in markets if m.title == "December 15, 2026")
    assert dec15.question == "Will Predict.fun launch a token by December 15, 2026?"
    assert dec15.outcomes == ("Yes", "No")
    assert dec15.token_for("Yes") == DEC15_YES
    assert dec15.token_for("no") == DEC15_NO
    with pytest.raises(PolymarketError):
        dec15.token_for("Maybe")


def test_select_by_exact_title_does_not_confuse_years(gamma_event):
    chosen, skipped = select_markets(markets_from(gamma_event), ["December 15, 2026", "December 31, 2026"], "事件")
    assert [m.title for m in chosen] == ["December 15, 2026", "December 31, 2026"]
    assert skipped == []


def test_select_ambiguous_keyword_is_an_error(gamma_event):
    with pytest.raises(PolymarketError, match="多个"):
        select_markets(markets_from(gamma_event), ["December 31"], "事件")  # 2026 和 2027 都能对上


def test_select_unique_substring_is_fine(gamma_event):
    chosen, _ = select_markets(markets_from(gamma_event), ["december 15"], "事件")
    assert [m.title for m in chosen] == ["December 15, 2026"]


def test_select_typo_is_an_error_listing_open_markets(gamma_event):
    with pytest.raises(PolymarketError) as err:
        select_markets(markets_from(gamma_event), ["Decembr 15, 2026"], "事件")
    assert "December 31, 2026" in str(err.value)


def test_select_closed_market_is_skipped_not_fatal(gamma_event):
    """到期日过了的市场只是跳过，这样不用改配置也能继续监控剩下的。"""
    chosen, skipped = select_markets(markets_from(gamma_event), ["November 30, 2026", "December 31, 2026"], "事件")
    assert [m.title for m in chosen] == ["December 31, 2026"]
    assert [m.title for m in skipped] == ["November 30, 2026"]


def test_select_without_patterns_takes_all_open(gamma_event):
    chosen, skipped = select_markets(markets_from(gamma_event), [], "事件")
    assert len(chosen) == 6 and skipped == []


def test_market_missing_tokens_counts_as_closed():
    market = market_from_gamma({"id": "1", "question": "Q?", "outcomes": '["Yes","No"]', "clobTokenIds": None,
                                "active": True, "closed": False})
    assert not market.is_open
    assert market.title == "Q?"


# ---------------------------------------------------------------- 盘口与显示概率


def test_real_books_parse():
    books = {b.token_id: b for b in (Book.from_api(raw) for raw in load_fixture("clob_books.json"))}
    dec15, dec31 = books[DEC15_YES], books[DEC31_YES]
    # 接口返回的买盘是从低到高、卖盘从高到低，解析后要以最优价打头
    assert (dec15.best_bid, dec15.best_ask) == (0.26, 0.30)
    assert (dec31.best_bid, dec31.best_ask) == (0.646, 0.665)
    assert dec15.bids == sorted(dec15.bids, reverse=True) and dec15.asks == sorted(dec15.asks)
    quote = make_quote(dec15, None, 50)
    assert quote.display == pytest.approx(0.28)  # 与当时网页显示的 28% 一致
    assert not needs_last_trade(dec15)


def test_firm_bid_skips_dust_orders():
    book = Book("t", bids=[(0.50, 10), (0.31, 20), (0.30, 500)], asks=[(0.60, 5), (0.62, 300)])
    assert book.best_bid == 0.50
    assert book.firm_bid(0) == 0.50
    assert book.firm_bid(5) == 0.50  # 0.50 x 10 = 5 美元，刚好够
    assert book.firm_bid(50) == 0.30  # 5 + 6.2 = 11.2 美元不够，要数到 0.30 那一档
    assert book.firm_bid(1_000_000) is None
    assert book.firm_ask(50) == 0.62
    assert Book("t", bids=[], asks=[]).firm_bid(50) is None


def test_book_parsing_drops_bad_levels():
    book = Book.from_api({"asset_id": "t", "timestamp": "17", "bids": [
        {"price": "0.2", "size": "0"}, {"price": "abc", "size": "1"}, {"price": "0.1", "size": "3"}, {"size": "3"},
    ], "asks": None})
    assert book.bids == [(0.1, 3.0)] and book.asks == [] and book.ts_ms == 17
    assert Book.from_api({"bids": []}) is None and Book.from_api("nope") is None


def test_display_rule_tight_spread_uses_midpoint():
    quote = Quote(bid=0.26, ask=0.30, firm_bid=0.26, firm_ask=0.30, last=0.90)
    assert quote.tight and quote.display == pytest.approx(0.28)
    edge = Quote(bid=0.40, ask=0.50, firm_bid=0.40, firm_ask=0.50, last=0.90)
    assert edge.tight and edge.display == pytest.approx(0.45)  # 价差正好 10 美分仍取中间价


def test_display_rule_wide_spread_uses_last_trade():
    quote = Quote(bid=0.26, ask=0.60, firm_bid=0.26, firm_ask=0.60, last=0.55)
    assert not quote.tight and quote.display == pytest.approx(0.55)
    assert Quote(bid=0.26, ask=0.60, firm_bid=None, firm_ask=None, last=None).display is None
    one_sided = Quote(bid=None, ask=0.05, firm_bid=None, firm_ask=0.05, last=0.03)
    assert one_sided.spread is None and one_sided.display == pytest.approx(0.03)
    assert needs_last_trade(Book("t", bids=[(0.26, 100)], asks=[(0.60, 100)]))
    assert needs_last_trade(Book("t", bids=[], asks=[(0.60, 100)]))


# ---------------------------------------------------------------- 客户端


def test_client_resolves_event_url(gamma_event):
    client = client_for(FakePolymarket(gamma_event))
    markets, closed = client.resolve("https://polymarket.com/zh/event/" + SLUG, ["December 15, 2026"])
    assert [m.token_for("Yes") for m in markets] == [DEC15_YES] and closed == []
    assert markets[0].event_slug == SLUG


def test_client_resolves_bare_slugs_and_market_urls(gamma_event):
    client = client_for(FakePolymarket(gamma_event))
    by_event, _ = client.resolve(SLUG, ["December 31, 2026"])
    assert by_event[0].token_for("Yes") == DEC31_YES

    market_slug = "will-predictfun-launch-a-token-by-december-31-2026"
    for ref in (market_slug, "https://polymarket.com/market/" + market_slug,
                "https://polymarket.com/event/%s/%s" % (SLUG, market_slug)):
        markets, closed = client.resolve(ref, [])
        assert [m.title for m in markets] == ["December 31, 2026"] and closed == []
    assert markets[0].event_slug == SLUG

    closed_slug = "will-predictfun-launch-a-token-by-november-30-2026"
    markets, closed = client.resolve(closed_slug, [])
    assert markets == [] and [m.title for m in closed] == ["November 30, 2026"]


def test_client_unknown_event_is_an_error(gamma_event):
    client = client_for(FakePolymarket(gamma_event))
    with pytest.raises(PolymarketError, match="找不到"):
        client.resolve("https://polymarket.com/event/no-such-event", [])
    with pytest.raises(PolymarketError, match="找不到"):
        client.resolve("no-such-slug", [])


def test_client_books_omit_closed_tokens(gamma_event):
    fake = FakePolymarket(gamma_event)
    fake.set_book(DEC15_YES, 0.26, 0.30)
    books = client_for(fake).books([DEC15_YES, "closed-token"])
    assert list(books) == [DEC15_YES] and books[DEC15_YES].best_bid == 0.26


def test_client_last_trades_and_history(gamma_event):
    fake = FakePolymarket(gamma_event)
    fake.lasts[DEC15_YES] = "0.250"
    fake.history[DEC15_YES] = [{"t": 200, "p": 0.3}, {"t": 100, "p": 0.28}, {"t": "bad"}]
    client = client_for(fake)
    assert client.last_trades([DEC15_YES, DEC31_YES]) == {DEC15_YES: 0.25}
    assert client.price_history(DEC15_YES, 0, 300) == [(100.0, 0.28), (200.0, 0.3)]
    assert client.price_history("unknown", 0, 300) == []


def test_client_reports_http_errors(gamma_event):
    fake = FakePolymarket(gamma_event)
    fake.fail_books = 1
    client = client_for(fake)
    with pytest.raises(PolymarketError) as err:
        client.books([DEC15_YES])
    assert err.value.status == 500
    assert client.books([DEC15_YES]) == {}  # 下一次就恢复了


def test_client_wraps_network_errors():
    import requests

    class Broken:
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("boom")

    with pytest.raises(PolymarketError, match="连接 Polymarket 失败"):
        PolymarketClient(Broken()).books(["x"])
