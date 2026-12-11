"""Pure rules: event parsing, anchor, exits, P&L, pause rule, gates."""

import json
import unittest

from listings import core
from listings.core import MIN, Candle, Limits

T = 1_800_000_000_000


def flat(t, px=100.0):
    return Candle(t, px, px, px, px, 1)


class ParseEvent(unittest.TestCase):
    def test_worker_record_with_json_body(self):
        rec = {"id": 52, "service": "coinsentry", "recv_ms": 1794289237072, "body": json.dumps({
            "event": "listing_live", "listing": {"exchange": "Upbit", "baseAssetSymbol": "HYPE",
                                                 "pairSymbols": ["USDT-HYPE", "KRW-HYPE", "BTC-HYPE"],
                                                 "detectedAtMs": 1794289236176}})}
        ev = core.parse_event(rec)
        self.assertEqual((ev.id, ev.exchange, ev.symbol, ev.detected_ms), ("52", "Upbit", "HYPE", 1794289236176))
        self.assertEqual(core.krw_market(ev), "KRW-HYPE")

    def test_flat_csv_row_with_pipe_pairs(self):
        ev = core.parse_event({"id": "36", "event": "listing_live", "exchange": "Bithumb", "symbol": "MAGMA",
                               "pairs": "KRW-MAGMA", "detected_ms": "1793869505722", "recv_ms": "1793869506689"})
        self.assertEqual((ev.pairs, ev.recv_ms), (("KRW-MAGMA",), 1793869506689))

    def test_missing_id_or_recv_is_rejected(self):
        with self.assertRaises(ValueError):
            core.parse_event({"event": "listing_live", "recv_ms": 1})
        with self.assertRaises(ValueError):
            core.parse_event({"id": 1, "event": "listing_live"})


class Screen(unittest.TestCase):
    def ev(self, **kw):
        base = dict(id="1", exchange="Upbit", event="listing_live", symbol="X", pairs=("KRW-X",), detected_ms=T, recv_ms=T)
        return core.Event(**{**base, **kw})

    def test_reasons(self):
        self.assertIsNone(core.screen(self.ev()))
        self.assertEqual(core.screen(self.ev(event="listing_announced")), "non_listing_event")
        self.assertEqual(core.screen(self.ev(exchange="OKX")), "not_korean_exchange")
        self.assertEqual(core.screen(self.ev(pairs=("USDT-X", "BTC-X"))), "no_krw_pair")
        self.assertIsNone(core.screen(self.ev(exchange="Bithumb", pairs=())), "Bithumb is always KRW")

    def test_perp_status(self):
        self.assertEqual(core.perp_skip({}, "X"), "no_perp")
        self.assertEqual(core.perp_skip({"XUSDT": "SETTLING"}, "X"), "not_trading")
        self.assertIsNone(core.perp_skip({"XUSDT": "TRADING"}, "X"))


class Anchor(unittest.TestCase):
    def test_upbit_uses_first_trade_after_early_alert(self):
        recv = T + 15_000
        first = T + 47 * MIN  # Upbit's live alert fires 22-120 min before the first KRW trade
        self.assertEqual(core.anchor_ms("Upbit", first, recv), first)
        self.assertEqual(core.entry_minute(first), T + 49 * MIN)

    def test_upbit_never_anchors_earlier_than_a_minute_before_the_alert(self):
        self.assertEqual(core.anchor_ms("Upbit", T - 5 * MIN, T), T - MIN)

    def test_bithumb_anchors_at_the_earlier_of_trade_and_alert(self):
        recv = T + 40_000
        self.assertEqual(core.entry_minute(core.anchor_ms("Bithumb", T + 3 * MIN, recv)), T + 2 * MIN)
        self.assertEqual(core.entry_minute(core.anchor_ms("Bithumb", T - MIN, recv)), T + MIN)

    def test_first_trade_ignores_zero_volume_and_old_candles(self):
        candles = [Candle(T - 30 * MIN, 1, 1, 1, 1, 9), Candle(T + MIN, 1, 1, 1, 1, 0), Candle(T + 2 * MIN, 1, 1, 1, 1, 3)]
        self.assertEqual(core.first_trade_ms(candles, T), T + 2 * MIN)


class ShortPnl(unittest.TestCase):
    def test_short_gross_sign(self):
        self.assertAlmostEqual(core.short_gross_pct(100, 90), 10.0)
        self.assertAlmostEqual(core.short_gross_pct(100, 110), -10.0)

    def test_net_subtracts_study_cost_and_adds_funding(self):
        self.assertAlmostEqual(core.net_pct(10.0, 0.03), 9.43)

    def test_positive_funding_pays_the_short_negative_charges_it(self):
        rates = [(T, 0.5), (T + 8 * 60 * MIN, 0.0001), (T + 16 * 60 * MIN, -0.0003), (T + 25 * 60 * MIN, 0.9)]
        # (start, end]: the rate at T and the one after the exit are excluded
        self.assertAlmostEqual(core.funding_pct(rates, T, T + 24 * 60 * MIN), -0.02)

    def test_time_exit_at_close_of_candle_opening_24h_later(self):
        tend = T + core.HOLD_MIN * MIN
        candles = [flat(t) for t in range(T, tend, MIN)] + [Candle(tend, 100, 100, 88, 90, 1)]
        self.assertIsNone(core.simulate_exit(candles, T, 100.0, now_ms=tend + MIN - 1), "last candle not closed yet")
        ex = core.simulate_exit(candles, T, 100.0, now_ms=tend + MIN)
        self.assertEqual((ex.ms, ex.px, ex.reason), (tend, 90, "time"))

    def test_stop_at_plus_20_on_candle_high_fills_at_worse_of_level_and_close(self):
        candles = [flat(T), Candle(T + MIN, 100, 119.9, 99, 110, 1), Candle(T + 2 * MIN, 110, 125, 110, 118, 1),
                   Candle(T + 3 * MIN, 118, 140, 118, 130, 1)]
        ex = core.simulate_exit(candles, T, 100.0, now_ms=T + 10 * MIN)
        self.assertEqual((ex.ms, ex.reason), (T + 2 * MIN, "stop"))
        self.assertAlmostEqual(core.short_gross_pct(100.0, ex.px), -20.0)
        gap = [flat(T), Candle(T + MIN, 100, 130, 100, 126, 1)]
        self.assertAlmostEqual(core.short_gross_pct(100.0, core.simulate_exit(gap, T, 100.0, T + 5 * MIN).px), -26.0)

    def test_open_candle_cannot_trigger_stop(self):
        candles = [flat(T), Candle(T + MIN, 100, 130, 100, 126, 1)]
        self.assertIsNone(core.simulate_exit(candles, T, 100.0, now_ms=T + 2 * MIN - 1))


class Pause(unittest.TestCase):
    LIMITS = Limits(pause_loss_streak=4, pause_drawdown_pts=30.0)

    def test_straight_losses(self):
        self.assertIsNone(core.pause_reason([5, -1, -1, -1], self.LIMITS))
        self.assertEqual(core.pause_reason([5, -1, -1, -1, -1], self.LIMITS), "paused_loss_streak")
        self.assertIsNone(core.pause_reason([-1, -1, -1, -1, 2], self.LIMITS))

    def test_cumulative_drawdown(self):
        self.assertIsNone(core.pause_reason([-15.6, 3, -15.6], self.LIMITS))
        self.assertEqual(core.pause_reason([-15.6, 1, -15.6], self.LIMITS), "paused_drawdown")

    def test_neutral_defaults_are_conservative(self):
        self.assertEqual(core.pause_reason([-1, -1, -1]), "paused_loss_streak")
        self.assertEqual(core.pause_reason([-6.0, 1, -6.0]), "paused_drawdown")

    def test_limits_read_from_env(self):
        lim = Limits.from_env({"LISTINGS_MAX_OPEN": "3", "LISTINGS_PAUSE_LOSS_STREAK": "6",
                               "LISTINGS_PAUSE_DRAWDOWN_PTS": "12.5", "LISTINGS_GATE_MIN_N": "7",
                               "LISTINGS_GATE_MEDIAN_NET_PCT": "1.5"})
        self.assertEqual((lim.max_open, lim.pause_loss_streak, lim.pause_drawdown_pts, lim.gate_min_n,
                          lim.gate_median_net_pct, lim.gate_win_rate_pct), (3, 6, 12.5, 7, 1.5, None))
        self.assertEqual(Limits.from_env({}), Limits())


class Gates(unittest.TestCase):
    LIMITS = Limits(gate_min_n=20, gate_median_net_pct=3.0, gate_win_rate_pct=60.0, gate_max_best_share_pct=35.0)

    def by_name(self, nets):
        return {g.name: g.passed for g in core.gates(nets, self.LIMITS)}

    def test_twenty_steady_winners_pass_everything(self):
        self.assertTrue(all(self.by_name([3.5 + i * 0.1 for i in range(20)]).values()))

    def test_each_gate_fails_on_its_own(self):
        good = [3.5 + i * 0.1 for i in range(20)]
        self.assertFalse(self.by_name(good[:19])["n"])
        self.assertFalse(self.by_name([2.8] * 20)["median_net"])
        self.assertFalse(self.by_name([10] * 11 + [-1] * 9)["win_rate"])  # 55%
        self.assertFalse(self.by_name([-1] * 10 + [1] * 9 + [100])["median_ex_best"])
        self.assertFalse(self.by_name([1.0] * 19 + [30.0])["best_share_of_total"])  # 30/49 = 61%

    def test_empty_ledger_fails_closed(self):
        self.assertFalse(any(self.by_name([]).values()))

    def test_unconfigured_gates_never_pass(self):
        by = {g.name: (g.passed, g.rule) for g in core.gates([3.5 + i * 0.1 for i in range(20)])}
        for name in ("n", "median_net", "win_rate", "best_share_of_total"):
            self.assertEqual(by[name], (False, "unset"))


if __name__ == "__main__":
    unittest.main()
