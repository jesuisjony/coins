"""BinanceFuturesExecutor against a mocked transport. No network, no keys."""

import random
import unittest
from decimal import Decimal

from listings import executors as ex
from listings.core import HOLD_MIN, MIN
from listings.executors import (BinanceError, BinanceFuturesExecutor, LiveRefused, SkipEntry, StopFailed, client_id,
                                live_config, sign)
from listings.latency import Recorder
from listings.mock_fapi import EXCHANGE_INFO, SYM
from listings.mock_fapi import FakeAccount as Exchange

from .fakes import T0, Transport

ENV = {"BINANCE_FUTURES_API_KEY": "test-key", "BINANCE_FUTURES_API_SECRET": "test-secret",
       "LISTINGS_HARD_MAX_USD_PER_TRADE": "20", "LISTINGS_HARD_MAX_USD_TOTAL": "50"}
TRADE = {"id": "174", "symbol": "BTW", "entry_ms": T0, "entry_px": 0.12345, "qty": 162.0}


def executor(exchange, env=ENV, **kw):
    t = Transport(exchange)
    sleeps = []
    e = BinanceFuturesExecutor(env, transport=t, sleep=sleeps.append, clock_ms=lambda: 1591702613943,
                               rng=random.Random(7), **kw)
    return e, t, sleeps


def open_short(e, trade=TRADE):
    """The daemon's sequence for one entry: arm, prepare, fire."""
    e.arm(trade)
    rec = Recorder()
    return e.fire(trade, e.prepare(trade), T0, rec), rec


class Signing(unittest.TestCase):
    def test_binance_documented_example(self):
        # Public example from Binance's USDS-M futures docs ("SIGNED Endpoint Examples for POST /fapi/v1/order",
        # https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info). Not a real key.
        secret = "2b5eb11e18796d12d88f13dc27dbbd02c2cc51ff7059765ed9821957d82bb4d9"
        query = "symbol=BTCUSDT&side=BUY&type=LIMIT&quantity=1&price=9000&timeInForce=GTC&recvWindow=5000&timestamp=1591702613943"
        self.assertEqual(sign(secret, query), "3c661234138461fcc7a7d8746c6558c9842d4e10870d2ecbedf7777cad694af9")

    def test_every_signed_request_carries_key_header_timestamp_and_valid_signature(self):
        e, t, _ = executor(Exchange())
        open_short(e)
        signed = [r for r in t.requests if "signature" in r["params"]]
        self.assertTrue(signed)
        for r in signed:
            body, sig = r["query"].rsplit("&signature=", 1)
            self.assertEqual(sig, sign("test-secret", body))
            self.assertEqual((r["params"]["recvWindow"], r["params"]["timestamp"]), ("5000", "1591702613943"))
            self.assertEqual(r["headers"]["X-MBX-APIKEY"], "test-key")
            self.assertTrue(r["headers"]["User-Agent"])
        public = [r for r in t.requests if r["path"] in ("/fapi/v1/exchangeInfo", "/fapi/v1/premiumIndex")]
        self.assertTrue(all("signature" not in r["params"] for r in public))


class Gate(unittest.TestCase):
    def test_testnet_is_the_default(self):
        self.assertEqual(live_config(ENV).base_url, "https://testnet.binancefuture.com")

    def test_mainnet_needs_listings_live(self):
        main = {**ENV, "BINANCE_FUTURES_BASE_URL": "https://fapi.binance.com"}
        with self.assertRaises(LiveRefused):
            BinanceFuturesExecutor(main)
        with self.assertRaises(LiveRefused):
            BinanceFuturesExecutor({**main, "LISTINGS_LIVE": "1"})
        self.assertEqual(live_config({**main, "LISTINGS_LIVE": "true"}).base_url, "https://fapi.binance.com")

    def test_keys_required_and_never_in_repr(self):
        with self.assertRaises(LiveRefused):
            live_config({"BINANCE_FUTURES_API_KEY": "k"})
        self.assertNotIn("test-secret", repr(live_config(ENV)))

    def test_caps_default_to_the_env_ceilings_and_cannot_be_raised(self):
        cfg = live_config(ENV)
        self.assertEqual((cfg.max_usd_per_trade, cfg.max_usd_total), (20.0, 50.0))
        self.assertEqual(live_config({**ENV, "LISTINGS_MAX_USD_PER_TRADE": "10"}).max_usd_per_trade, 10.0)
        for k, v in (("LISTINGS_MAX_USD_PER_TRADE", "21"), ("LISTINGS_MAX_USD_TOTAL", "51"), ("LISTINGS_MAX_USD_PER_TRADE", "0")):
            with self.assertRaises(LiveRefused):
                live_config({**ENV, k: v})


class OpenShort(unittest.TestCase):
    def test_presets_at_arm_then_entry_and_stop_back_to_back(self):
        e, t, _ = executor(Exchange())
        e.arm(TRADE)
        self.assertEqual(t.paths(), ["GET /fapi/v1/positionSide/dual", "POST /fapi/v1/leverage",
                                     "POST /fapi/v1/marginType", "GET /fapi/v1/exchangeInfo"])
        by = {r["method"] + " " + r["path"]: r["params"] for r in t.requests}
        self.assertEqual(by["POST /fapi/v1/leverage"]["leverage"], "1")
        self.assertEqual(by["POST /fapi/v1/marginType"]["marginType"], "ISOLATED")
        prep = e.prepare(TRADE)
        t.requests.clear()
        fill = e.fire(TRADE, prep, T0, Recorder())
        self.assertEqual(t.paths(), ["POST /fapi/v1/order", "POST /fapi/v1/algoOrder"])
        order, stop = (r["params"] for r in t.requests)
        self.assertEqual((order["side"], order["type"], order["quantity"], order["newClientOrderId"]),
                         ("SELL", "MARKET", "162", client_id("174", "o")))  # floor(20 / 0.1234) = 162
        self.assertEqual((stop["algoType"], stop["type"], stop["side"], stop["reduceOnly"], stop["workingType"]),
                         ("CONDITIONAL", "STOP_MARKET", "BUY", "true", "MARK_PRICE"))
        # +20% of the ack's avgPrice 0.12345, floored to the 0.0001 tick
        self.assertEqual((stop["triggerPrice"], stop["quantity"], stop["clientAlgoId"]), ("0.1481", "162", client_id("174", "s")))
        self.assertEqual((fill.px, fill.qty, fill.ms), (0.12345, 162.0, T0 + 2000))

    def test_fire_records_every_stage_in_order(self):
        e, _, _ = executor(Exchange())
        _, rec = open_short(e)
        self.assertEqual([s[0] for s in rec.stamps], ["order_sent", "ack", "fill", "stop_sent", "stop_ack"])

    def test_unfilled_ack_puts_the_stop_on_the_prepared_mark(self):
        e, t, _ = executor(Exchange(ack_status="NEW"))
        fill, rec = open_short(e)
        stop = next(r["params"] for r in t.requests if r["path"] == "/fapi/v1/algoOrder")
        self.assertEqual(stop["triggerPrice"], "0.148")  # 0.1234 * 1.2 = 0.14808, floored to the tick
        self.assertEqual(t.paths()[-2:], ["POST /fapi/v1/algoOrder", "GET /fapi/v1/order"])
        self.assertEqual(fill.px, 0.12345)
        self.assertEqual([s[0] for s in rec.stamps], ["order_sent", "ack", "stop_sent", "stop_ack", "fill"])

    def test_stop_failure_closes_the_position_reduce_only(self):
        x = Exchange()
        x.fail_next["POST /fapi/v1/algoOrder"] = [(400, {"code": -2021, "msg": "Order would immediately trigger."})]
        e, t, _ = executor(x)
        e.arm(TRADE)
        prep = e.prepare(TRADE)
        t.requests.clear()
        with self.assertRaises(StopFailed) as cm:
            e.fire(TRADE, prep, T0, Recorder())
        paths = t.paths()
        self.assertEqual(paths[:2], ["POST /fapi/v1/order", "POST /fapi/v1/algoOrder"])
        close = [r["params"] for r in t.requests if r["method"] == "POST" and r["path"] == "/fapi/v1/order"][1]
        self.assertEqual((close["side"], close["type"], close["reduceOnly"], close["quantity"], close["newClientOrderId"]),
                         ("BUY", "MARKET", "true", "162", client_id("174", "c")))
        self.assertEqual(x._amt(), "0")
        self.assertEqual((cm.exception.fill.px, cm.exception.exit.reason), (0.12345, "stop_failed"))

    def test_client_ids_are_deterministic_and_valid(self):
        self.assertEqual(client_id("174", "o"), client_id("174", "o"))
        self.assertNotEqual(client_id("174", "o"), client_id("175", "o"))
        self.assertRegex(client_id("weird id/ü", "s"), r"^[\.A-Z\:/a-z0-9_-]{1,36}$")

    def test_recover_adopts_a_sent_entry_without_submitting_again(self):
        x = Exchange()
        e, t, _ = executor(x)
        fill, _ = open_short(e)
        t.requests.clear()
        self.assertEqual(e.recover(TRADE, T0), fill)
        self.assertNotIn("POST /fapi/v1/order", t.paths())
        self.assertNotIn("POST /fapi/v1/algoOrder", t.paths())

    def test_recover_reports_an_entry_that_never_reached_the_book(self):
        e, t, _ = executor(Exchange())
        self.assertIsNone(e.recover(TRADE, T0))
        self.assertEqual(t.paths(), ["GET /fapi/v1/order"])

    def test_ambiguous_failure_queries_by_client_id_before_retrying(self):
        x = Exchange(lose_order_response=True)  # the order reaches the book, the response is a 503
        e, t, sleeps = executor(x)
        fill, _ = open_short(e)
        self.assertEqual(t.paths().count("POST /fapi/v1/order"), 1)
        self.assertEqual(t.paths()[-3:], ["POST /fapi/v1/order", "GET /fapi/v1/order", "POST /fapi/v1/algoOrder"])
        self.assertEqual((fill.qty, sleeps), (162.0, []))

    def test_existing_position_on_symbol_is_refused(self):
        e, t, _ = executor(Exchange(positions=[{"symbol": SYM, "positionAmt": "-5", "notional": "-0.6"}]))
        with self.assertRaisesRegex(SkipEntry, "existing_position"):
            e.prepare(TRADE)
        self.assertNotIn("POST /fapi/v1/order", t.paths())

    def test_hedge_mode_is_refused(self):
        e, t, _ = executor(Exchange(dual=True))
        with self.assertRaises(LiveRefused):
            e.arm(TRADE)
        self.assertNotIn("POST /fapi/v1/order", t.paths())

    def test_total_open_notional_cap(self):
        e, t, _ = executor(Exchange(positions=[{"symbol": "AUSDT", "positionAmt": "-1", "notional": "-35"}]))
        with self.assertRaisesRegex(SkipEntry, "total_cap"):
            e.prepare(TRADE)
        self.assertNotIn("POST /fapi/v1/order", t.paths())

    def test_lower_per_trade_cap_sizes_down(self):
        e, t, _ = executor(Exchange(), env={**ENV, "LISTINGS_MAX_USD_PER_TRADE": "10"})
        open_short(e)
        order = next(r["params"] for r in t.requests if r["method"] == "POST" and r["path"] == "/fapi/v1/order")
        self.assertEqual(order["quantity"], "81")  # floor(10 / 0.1234)

    def test_order_below_min_notional_is_rejected(self):
        e, t, _ = executor(Exchange(mark="30"))  # 20/30 rounds down to 0 at step 1
        with self.assertRaisesRegex(SkipEntry, "order_too_small"):
            e.prepare(TRADE)
        self.assertNotIn("POST /fapi/v1/order", t.paths())


class Rounding(unittest.TestCase):
    F = ex.parse_filters(EXCHANGE_INFO, SYM)

    def test_quantity_floors_to_step_and_respects_market_max(self):
        f = ex.Filters(Decimal("0.001"), Decimal("0.001"), Decimal("0.5"), Decimal("0.1"), Decimal("5"))
        self.assertEqual(ex.order_qty(20, 61.37, f), Decimal("0.325"))
        self.assertEqual(ex.order_qty(20, 10, f), Decimal("0.5"))
        with self.assertRaises(SkipEntry):
            ex.order_qty(4, 61.37, f)  # 0.065 * 61.37 = 3.99 < MIN_NOTIONAL 5

    def test_market_lot_size_wins_over_lot_size(self):
        self.assertEqual(self.F.max_qty, Decimal("500000"))

    def test_stop_price_rounds_down_to_tick(self):
        self.assertEqual(ex.stop_price(0.12345, self.F.tick), Decimal("0.1481"))
        self.assertEqual(ex.fmt(ex.stop_price(0.12345, self.F.tick)), "0.1481")


class RateLimits(unittest.TestCase):
    def test_429_respects_retry_after_then_succeeds(self):
        x = Exchange()
        x.fail_next["GET /fapi/v1/positionSide/dual"] = [(429, {"code": -1003, "msg": "Too many requests"}, {"Retry-After": "7"})]
        e, t, sleeps = executor(x)
        e.require_one_way()
        self.assertEqual(t.paths().count("GET /fapi/v1/positionSide/dual"), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 7)

    def test_backoff_is_exponential_with_jitter_and_bounded(self):
        x = Exchange()
        x.fail_next["GET /fapi/v1/positionSide/dual"] = [(429, {"code": -1003, "msg": "slow down"}, {})] * 10
        e, t, sleeps = executor(x, retries=4)
        with self.assertRaises(BinanceError) as cm:
            e.require_one_way()
        self.assertEqual(cm.exception.status, 429)
        self.assertEqual(t.paths().count("GET /fapi/v1/positionSide/dual"), 5)
        self.assertEqual(len(sleeps), 4)
        for i, s in enumerate(sleeps):
            self.assertTrue(2 ** i * 0.5 <= s <= 2 ** i, (i, s))

    def test_418_with_long_ban_raises_without_sleeping(self):
        x = Exchange()
        x.fail_next["GET /fapi/v1/positionSide/dual"] = [(418, {"code": -1003, "msg": "banned"}, {"Retry-After": "3600"})]
        e, _, sleeps = executor(x)
        with self.assertRaises(BinanceError):
            e.require_one_way()
        self.assertEqual(sleeps, [])

    def test_errors_never_include_secret_or_signature(self):
        x = Exchange()
        x.fail_next["GET /fapi/v1/positionSide/dual"] = [(401, {"code": -2015, "msg": "Invalid API-key"}, {})]
        e, t, _ = executor(x)
        with self.assertRaises(BinanceError) as cm:
            e.require_one_way()
        sig = t.requests[-1]["params"]["signature"]
        for secret in ("test-secret", "test-key", sig):
            self.assertNotIn(secret, str(cm.exception))


class Exits(unittest.TestCase):
    def opened(self):
        x = Exchange()
        e, t, _ = executor(x)
        open_short(e)
        t.requests.clear()
        return x, e, t

    def test_time_exit_closes_reduce_only_then_cancels_stop(self):
        x, e, t = self.opened()
        out = e.poll_exit(TRADE, T0 + HOLD_MIN * MIN)
        self.assertEqual(t.paths(), ["GET /fapi/v1/order", "GET /fapi/v3/positionRisk", "GET /fapi/v1/order",
                                     "POST /fapi/v1/order", "GET /fapi/v1/openAlgoOrders", "DELETE /fapi/v1/algoOrder"])
        close = next(r["params"] for r in t.requests if r["method"] == "POST")
        self.assertEqual((close["side"], close["type"], close["reduceOnly"], close["quantity"], close["newClientOrderId"]),
                         ("BUY", "MARKET", "true", "162", client_id("174", "c")))
        self.assertEqual(out.reason, "time")
        self.assertEqual(x.algo, [])

    def test_open_position_keeps_its_stop(self):
        x, e, t = self.opened()
        self.assertIsNone(e.poll_exit(TRADE, T0 + 60 * MIN))
        self.assertNotIn("POST /fapi/v1/algoOrder", t.paths())
        x.algo.clear()  # someone cancelled the stop: the next poll puts it back
        e.poll_exit(TRADE, T0 + 61 * MIN)
        self.assertIn("POST /fapi/v1/algoOrder", t.paths())

    def test_flat_position_reads_the_stop_fill(self):
        x, e, _ = self.opened()
        x.positions = [{"symbol": SYM, "positionAmt": "0", "notional": "0"}]
        x.algo.clear()
        out = e.poll_exit(TRADE, T0 + 60 * MIN)
        self.assertEqual((out.reason, out.px, out.ms), ("stop", 0.1490, T0 + 3 * MIN))


if __name__ == "__main__":
    unittest.main()
