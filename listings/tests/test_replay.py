"""Replay the playbook's KRW-open Binance perp shorts through the ledger and report.

Fixture: a copy of the study playbook output krw_perp_short_events.csv. FIGHT has no
24h result yet, so the replay has 8 events. Playbook (out/final_numbers.json, krw_short):
n=8, wins=7, net_study_med=12.72, net_study_mean=9.15, worst=-20.0. Exact values from this
replay: median 12.716023551528142, mean 9.150338135815751, win rate 87.5% (7/8).
"""

import csv
import unittest
from pathlib import Path

from listings import core, engine
from listings.core import Event
from listings.store import Store

from .fakes import TEST_LIMITS

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "krw_perp_short_events.csv"


def load_ledger(store: Store) -> list[dict]:
    with FIXTURE.open() as fh:
        rows = [r for r in csv.DictReader(fh) if r["sh1440_s_gross"]]
    for i, r in enumerate(rows):
        gross, fund = float(r["sh1440_s_gross"]), float(r["sh1440_s_fund"])
        tid = f"{r['exchange']}-{r['sym']}"
        store.insert_event(Event(tid, r["exchange"], "listing_live", r["sym"], (f"KRW-{r['sym']}",), i, i), {}, 0)
        stopped = r["sh1440_s_stopped"] == "True"
        store.update(tid, 0, state="stopped" if stopped else "closed", executor="paper", entry_ms=i, exit_ms=i + 1,
                     entry_px=1.0, exit_px=1 - gross / 100, exit_reason="stop" if stopped else "time",
                     gross_pct=gross, funding_pct=fund, net_pct=core.net_pct(gross, fund))
    return rows


class Replay(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.rows = load_ledger(self.store)
        self.rep = engine.report(self.store, limits=TEST_LIMITS)

    def test_events(self):
        self.assertEqual([f"{r['exchange']} {r['sym']}" for r in self.rows],
                         ["Bithumb MAGMA", "Upbit HYPE", "Bithumb HYPE", "Upbit ON", "Bithumb ON", "Bithumb SQD",
                          "Bithumb BTW", "Bithumb BLESS"])

    def test_reproduces_playbook_numbers(self):
        s = self.rep["summary"]
        self.assertEqual((s["n"], s["wins"], s["win_rate_pct"]), (8, 7, 87.5))
        self.assertAlmostEqual(s["median_net_pct"], 12.716023551528142, places=9)
        self.assertAlmostEqual(s["mean_net_pct"], 9.150338135815751, places=9)
        # final_numbers.json krw_short, rounded to 2 dp
        self.assertEqual((round(s["median_net_pct"], 2), round(s["mean_net_pct"], 2)), (12.72, 9.15))

    def test_btw_is_the_only_loss_and_was_stopped_at_minus_20(self):
        losers = [t for t in self.rep["trades"] if t["net_pct"] <= 0]
        self.assertEqual([(t["symbol"], t["state"], t["exit_reason"], t["gross_pct"]) for t in losers],
                         [("BTW", "stopped", "stop", -20.0)])

    def test_gates_on_the_playbook_sample(self):
        gates = {g["name"]: g["passed"] for g in self.rep["gates"]}
        self.assertEqual(gates, {"n": False, "median_net": True, "win_rate": True, "median_ex_best": True,
                                 "best_share_of_total": True})
        s = self.rep["summary"]
        self.assertAlmostEqual(s["median_ex_best_pct"], 7.721276135544346)  # SQD, after dropping Upbit ON
        self.assertAlmostEqual(s["best_share_pct"], 32.886672963022, places=6)  # Upbit ON 24.07 of 73.20 pts

    def test_not_paused(self):
        self.assertIsNone(self.rep["paused"])


if __name__ == "__main__":
    unittest.main()
