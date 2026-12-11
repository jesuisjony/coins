"""Per-event stage timestamps and their report.

Each stamp has a wall clock (ms since epoch) and a monotonic clock (ns). Deltas use the monotonic
clock when both stamps came from the same process run, and the wall clock otherwise.
"""

from __future__ import annotations

import math
import os
import time

STAGES = ("alert_received", "armed", "first_krw_trade_seen", "decision", "order_sent", "ack", "fill",
          "stop_sent", "stop_ack")
# A restart re-arms and re-probes; keep the first time each of these happened.
FIRST_WINS = frozenset(("alert_received", "armed", "first_krw_trade_seen"))
HEADLINE = ("decision", "order_sent")
RUN = f"{os.getpid()}-{time.time_ns()}"


def now() -> tuple[float, int]:
    return time.time() * 1000, time.monotonic_ns()


class Recorder:
    """Collects stamps in memory during a fire, so nothing but the clock reads sits on the hot path."""

    def __init__(self):
        self.stamps: list[tuple[str, float, int]] = []

    def __call__(self, stage: str) -> None:
        self.stamps.append((stage, *now()))


def delta_ms(a: dict, b: dict) -> float:
    if a["run"] == b["run"]:
        return (b["mono_ns"] - a["mono_ns"]) / 1e6
    return b["wall_ms"] - a["wall_ms"]


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "max": None}
    return {"n": len(values), "p50": percentile(values, 50), "p95": percentile(values, 95), "max": max(values)}


def pairs() -> list[tuple[str, str]]:
    return list(zip(STAGES, STAGES[1:]))


def report(by_trade: dict[str, dict[str, dict]]) -> dict:
    """by_trade: trade id -> stage -> stamp row. Deltas between consecutive stages that both exist."""
    events = []
    series: dict[str, list[float]] = {f"{a}->{b}": [] for a, b in pairs()}
    for tid, st in by_trade.items():
        deltas = {}
        for a, b in pairs():
            if a in st and b in st:
                d = delta_ms(st[a], st[b])
                deltas[f"{a}->{b}"] = d
                series[f"{a}->{b}"].append(d)
        events.append({"id": tid, "stages": [s for s in STAGES if s in st], "deltas_ms": deltas})
    summary = {k: stats(v) for k, v in series.items()}
    return {"headline": "->".join(HEADLINE), "headline_ms": summary["->".join(HEADLINE)], "summary": summary,
            "events": events}


def _ms(v) -> str:
    return "-" if v is None else f"{v:.3f}"


def format_report(rep: dict) -> str:
    h = rep["headline_ms"]
    lines = [f"{rep['headline']} (ms): n={h['n']} p50={_ms(h['p50'])} p95={_ms(h['p95'])} max={_ms(h['max'])}", ""]
    for e in rep["events"]:
        lines.append(f"{e['id']}: " + ", ".join(f"{k} {_ms(v)}" for k, v in e["deltas_ms"].items()))
    lines += ["", f"{'stage delta (ms)':<36} {'n':>4} {'p50':>10} {'p95':>10} {'max':>10}"]
    for k, s in rep["summary"].items():
        lines.append(f"{k:<36} {s['n']:>4} {_ms(s['p50']):>10} {_ms(s['p95']):>10} {_ms(s['max']):>10}")
    return "\n".join(lines)
