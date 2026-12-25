# Second-Wave Breadth — pump.fun 6H Paper Sprint

[![make.fun](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899) [![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/kunala23/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/leaderboard) [![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/kunala23/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

A paper-trading bot for the make.fun pump.fun replay harness
(`agent-fun/replay/v2`). It reads the harness `hello` line, answers every
`batch` with one reply of `orders` for that slot, and never touches a
network, a wallet, or real money.

## Strategy

Most fresh pump.fun coins either die at birth or spike once and bleed
out. This bot ignores the first spike and buys the **second wave**:

- **Demand already proven** — price at least 1.35× the creation price,
  at least 18 distinct buyers, at least 35 trades, 2–35 SOL of real
  quote reserves in the curve, coin age 150–9,000 slots.
- **A real pullback, not a collapse** — price between 62% and 85% of
  its peak.
- **Breadth returning** — in the last 300 slots, at least 6 distinct
  buyers, net buying of at least 0.25 SOL, and buy SOL at least 1.6×
  sell SOL.
- **Small and once** — one 0.04 SOL paper stake per coin (capped by the
  harness size cap), never a second entry into the same coin.
- **Quick exits** — take-profit at +20% mark, stop-loss at −10%, a
  trailing exit that arms at +15% and fires 7% below the best mark, a
  900-slot time stop, a stale-coin exit after 450 slots without a
  trade, and an exit if the curve drains below 0.8 SOL real reserves.

Parameters were revised over several passes against the kit dev window
(deeper pullback, tighter stop, shorter hold); the reasoning is in the
comments in `main.py`.

## Dev result (local approximation, not the house grader)

Evaluated with `tools/backtest.py` on the kit dev dataset (128,058
events, 1,222 coins): orders fill 2 slots after decision against
constant-product virtual reserves, charged 125 bps (protocol + creator
fallback) plus 0.000105 SOL tx fee per order, positions flattened at
the end.

| metric | dev |
| --- | --- |
| net PnL | **+0.0782 SOL** on 10 SOL paper capital |
| round trips | 65 (all ≥ 0.01 SOL, 65 distinct coins) |
| win rate | 46.2% (30/65) |
| max drawdown | 0.52% |
| best / worst round trip | +0.0536 / −0.0138 SOL |
| rejected orders | 0 |

Honest caveats: this is one dev window and a local approximation of
the house replay, not the house grade. The single best coin
contributes most of the net PnL, the first draft of this strategy lost
money on the same window, and nothing here proves an edge on the
unseen final window.

## Run

```sh
# protocol smoke tests
python3 tests/test_main.py

# dev backtest against an unpacked kit
python3 tools/backtest.py /path/to/unpacked-kit --json

# as the harness runs it (hello/batch JSON lines on stdin)
PYTHONHASHSEED=0 python3 -P -s main.py
```

Standard library only; no dependencies, no network, deterministic:
orders are decided only from batch events, with sorted tie-breaking.
