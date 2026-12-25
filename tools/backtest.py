"""Local paper backtest of main.py on a make.fun kit dev dataset.

This is an approximation of the house replay, not the house grader: it
groups dev events into per-slot batches, asks the bot for orders, and
fills each order 2 slots later (the kit latency) against the bonding
curve reserves known at that moment, charging the kit's fallback fees
(95 bps protocol + 30 bps creator) plus base+priority tx fees.  Curve
math is constant-product on virtual reserves.  Positions left open at
the end are flattened at the last known price, like the replay does.

Usage:
    python3 tools/backtest.py <kit-dir> [--json]

<kit-dir> is the unpacked kit containing dataset/events/part-*.ndjson.gz.
Paper only: no network, no wallet, no real orders.
"""

import gzip
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import main as strategy  # noqa: E402

CAPITAL = 10_000_000_000          # 10 SOL, per competition.yaml
TX_FEE = 5_000 + 100_000          # base + priority, per competition.yaml
FEE_BPS = 95 + 30                 # protocol + creator fallback
LATENCY_SLOTS = 2
CAPS = {
    "max_open_positions": 5,
    "max_order_bps_of_real_reserve": 100,
    "max_orders_per_batch": 16,
}


def load_events(kit_dir):
    events_dir = os.path.join(kit_dir, "dataset", "events")
    events = []
    for name in sorted(os.listdir(events_dir)):
        if not name.endswith(".ndjson.gz"):
            continue
        with gzip.open(os.path.join(events_dir, name), "rt") as handle:
            for line in handle:
                if line.strip():
                    events.append(json.loads(line))
    events.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    return events


class Sim:
    """Cash/positions/curves plus delayed fills, mirroring the harness."""

    def __init__(self):
        self.cash = CAPITAL
        self.positions = {}       # mint -> [tokens, cost_lamports]
        self.curves = {}          # mint -> [virtual_quote, virtual_token, real_quote, complete]
        self.pending_fills = []   # (fill_slot, order)
        self.fills = []           # fills to report in the next batch
        self.round_trips = []     # (mint, buy_lamports, pnl_lamports)
        self.buy_cost = {}        # mint -> lamports spent on the open buy
        self.peak_equity = CAPITAL
        self.max_drawdown = 0.0
        self.rejected = 0

    def observe(self, event):
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            self.curves[mint] = [
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
                0,
                False,
            ]
        elif kind == "TradeEvent":
            self.curves[mint] = [
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
                int(event["real_quote_reserves"]),
                self.curves.get(mint, [0, 0, 0, False])[3],
            ]
        elif kind == "CompleteEvent":
            if mint in self.curves:
                self.curves[mint][3] = True

    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            curve = self.curves.get(mint)
            if curve and curve[1] > 0:
                total += int(tokens * curve[0] / curve[1])
        return total

    def _fill_buy(self, order):
        mint = order["mint"]
        quote = int(order["quote_lamports"])
        curve = self.curves.get(mint)
        self.cash -= TX_FEE
        if curve is None or curve[3] or self.cash < quote:
            self.rejected += 1
            return {"client_id": order["client_id"], "status": "rejected"}
        cap = curve[2] * CAPS["max_order_bps_of_real_reserve"] // 10_000
        if quote > cap or len(self.positions) >= CAPS["max_open_positions"]:
            self.rejected += 1
            return {"client_id": order["client_id"], "status": "rejected"}
        net = quote * (10_000 - FEE_BPS) // 10_000
        vq, vt = curve[0], curve[1]
        tokens = vt - (vq * vt) // (vq + net)
        if tokens <= 0:
            self.rejected += 1
            return {"client_id": order["client_id"], "status": "rejected"}
        self.cash -= quote
        held = self.positions.setdefault(mint, [0, 0])
        held[0] += tokens
        held[1] += quote + TX_FEE
        self.buy_cost[mint] = self.buy_cost.get(mint, 0) + quote
        return {"client_id": order["client_id"], "status": "filled"}

    def _fill_sell(self, order):
        mint = order["mint"]
        tokens = int(order["token_amount"])
        curve = self.curves.get(mint)
        self.cash -= TX_FEE
        held = self.positions.get(mint)
        if curve is None or curve[3] or not held or held[0] < tokens:
            self.rejected += 1
            return {"client_id": order["client_id"], "status": "rejected"}
        vq, vt = curve[0], curve[1]
        gross = vq - (vq * vt) // (vt + tokens)
        proceeds = gross * (10_000 - FEE_BPS) // 10_000
        self.cash += proceeds
        cost = held[1]
        del self.positions[mint]
        buy = self.buy_cost.pop(mint, 0)
        self.round_trips.append((mint, buy, proceeds - TX_FEE - cost))
        return {"client_id": order["client_id"], "status": "filled"}

    def run_due_fills(self, slot):
        due = [item for item in self.pending_fills if item[0] <= slot]
        self.pending_fills = [item for item in self.pending_fills if item[0] > slot]
        for _fill_slot, order in due:
            if order["side"] == "buy":
                self.fills.append(self._fill_buy(order))
            else:
                self.fills.append(self._fill_sell(order))

    def account(self):
        return {
            "cash_lamports": str(self.cash),
            "positions": [
                {"mint": mint, "token_amount": str(tokens), "cost_lamports": str(cost)}
                for mint, (tokens, cost) in sorted(self.positions.items())
            ],
        }

    def flatten(self):
        for mint in list(self.positions):
            tokens, cost = self.positions[mint]
            curve = self.curves.get(mint)
            proceeds = 0
            if curve and curve[1] > 0:
                vq, vt = curve[0], curve[1]
                gross = vq - (vq * vt) // (vt + tokens)
                proceeds = gross * (10_000 - FEE_BPS) // 10_000
            self.cash += proceeds - TX_FEE
            buy = self.buy_cost.pop(mint, 0)
            self.round_trips.append((mint, buy, proceeds - TX_FEE - cost))
            del self.positions[mint]


def backtest(kit_dir):
    events = load_events(kit_dir)
    by_slot = defaultdict(list)
    for event in events:
        by_slot[event["slot"]].append(event)
    bot = strategy.SecondWaveBot()
    bot.on_hello({
        "type": "hello",
        "capital": {"lamports": str(CAPITAL)},
        "caps": CAPS,
    })
    sim = Sim()
    seq = 0
    slots = sorted(by_slot)
    for slot in slots:
        slot_events = by_slot[slot]
        for event in slot_events:
            sim.observe(event)
        sim.run_due_fills(slot)
        batch = {
            "type": "batch",
            "seq": seq,
            "slot": slot,
            "fills": sim.fills,
            "account": sim.account(),
            "marks": [],
            "events": slot_events,
        }
        sim.fills = []
        bot.apply_batch(batch)
        for order in bot.decide():
            sim.pending_fills.append((slot + LATENCY_SLOTS, order))
        equity = sim.equity()
        sim.peak_equity = max(sim.peak_equity, equity)
        if sim.peak_equity > 0:
            sim.max_drawdown = max(
                sim.max_drawdown, 1.0 - equity / sim.peak_equity)
        seq += 1
    if slots:
        sim.run_due_fills(slots[-1] + LATENCY_SLOTS + 1)
    sim.flatten()
    pnl = sim.cash - CAPITAL
    qualifying = [rt for rt in sim.round_trips if rt[1] >= 10_000_000]
    wins = [rt for rt in sim.round_trips if rt[2] > 0]
    return {
        "events": len(events),
        "batches": seq,
        "net_pnl_lamports": pnl,
        "net_pnl_sol": pnl / 1e9,
        "round_trips": len(sim.round_trips),
        "qualifying_round_trips_ge_0.01_sol": len(qualifying),
        "distinct_mints_round_tripped": len({rt[0] for rt in sim.round_trips}),
        "wins": len(wins),
        "win_rate": (len(wins) / len(sim.round_trips)) if sim.round_trips else 0.0,
        "max_drawdown": sim.max_drawdown,
        "rejected_orders": sim.rejected,
        "best_round_trip_sol": max((rt[2] for rt in sim.round_trips), default=0) / 1e9,
        "worst_round_trip_sol": min((rt[2] for rt in sim.round_trips), default=0) / 1e9,
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(2)
    result = backtest(sys.argv[1])
    if "--json" in sys.argv:
        print(json.dumps(result, indent=2))
    else:
        for key, value in result.items():
            print("%s: %s" % (key, value))
