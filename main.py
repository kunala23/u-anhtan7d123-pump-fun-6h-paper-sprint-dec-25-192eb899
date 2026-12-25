"""Second-wave breadth bot for the pump.fun replay harness (paper only).

Protocol: the harness sends one ``hello`` line, then one ``batch`` line per
slot it chooses to show, and this bot answers every batch with exactly one
reply line holding its ``orders`` for that slot.  Nothing here touches a
network, a wallet, or real money: orders are paper orders inside the
make.fun replay sandbox, decided only from the events in each batch.

Strategy idea, in one paragraph: most fresh pump.fun coins either die at
birth or spike once and bleed out.  This bot ignores the first spike.  It
waits for a coin that (a) already proved demand -- price well above its
creation price, many distinct buyers, real SOL in the curve -- (b) then
pulled back a meaningful amount from its peak without collapsing, and
(c) is now showing a second wave of buying breadth: several distinct
recent buyers whose SOL clearly outweighs recent selling.  Only then does
it buy a small, fixed paper stake, once per coin, and it leaves quickly:
take-profit, stop-loss, a trailing exit after a good run, a time stop,
and a stale-coin exit.  The point is many small, fee-aware round trips
across many coins rather than one heroic hold.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry parameters (revised over several passes; see README) ---
MIN_AGE_SLOTS = 150            # let the birth chaos settle (~1 minute)
MAX_AGE_SLOTS = 9_000          # after ~1 hour the second wave is stale news
MIN_REAL_QUOTE = 2 * LAMPORTS  # real SOL in curve: also lifts the size cap
MAX_REAL_QUOTE = 35 * LAMPORTS
MIN_UNIQUE_BUYERS = 18
MIN_TRADES = 35
MIN_PRICE_VS_BIRTH = 1.35      # demand was real, not a flatline
PULLBACK_MAX = 0.85            # at least 15% below the peak: shallower
                               # pullbacks on dev were mostly first-spike
                               # chases that kept bleeding after entry
PULLBACK_MIN = 0.62            # ... but not a collapse to 38%+ below it
RECENT_SLOTS = 300             # second-wave lookback window
MIN_RECENT_BUYERS = 6
MIN_RECENT_BUY_SELL_RATIO = 1.6
MIN_RECENT_NET = LAMPORTS // 4  # 0.25 SOL net recent buying
STAKE_LAMPORTS = 40_000_000     # 0.04 SOL paper stake per coin
MIN_STAKE_LAMPORTS = 15_000_000  # below this the round trip is not worth fees
BUY_SLIPPAGE_BPS = 2_500
SELL_SLIPPAGE_BPS = 3_000

# --- exit parameters ---
TAKE_PROFIT = 1.20
STOP_LOSS = 0.90               # tighter than the first draft's 0.86: a
                               # second wave that immediately fails rarely
                               # recovers, and fees make deep stops costly
TRAIL_ARM = 1.15               # trailing exit arms after +15% ...
TRAIL_GIVEBACK = 0.93          # ... and fires 7% below the best mark since
MAX_HOLD_SLOTS = 900           # ~6 minutes: on dev, second waves that
                               # had not paid by then mostly decayed
STALE_SLOTS = 450              # no trade for ~3 minutes: leave
MIN_HOLD_REAL_QUOTE = 800_000_000  # curve drained under 0.8 SOL: leave


class Coin:
    """Everything the bot remembers about one mint, from batch events."""

    __slots__ = (
        "mint", "created_slot", "birth_price", "peak_price", "price",
        "real_quote", "virtual_quote", "virtual_token", "trades",
        "buyers", "recent", "last_trade_slot", "complete", "traded",
        "entry_slot", "best_mark_ratio",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.birth_price = None
        self.peak_price = 0.0
        self.price = 0.0
        self.real_quote = 0
        self.virtual_quote = 0
        self.virtual_token = 0
        self.trades = 0
        self.buyers = set()
        self.recent = deque()  # (slot, is_buy, lamports, user)
        self.last_trade_slot = slot
        self.complete = False
        self.traded = False        # one paper entry per coin, ever
        self.entry_slot = None
        self.best_mark_ratio = 1.0

    def set_reserves(self, virtual_quote, virtual_token, real_quote):
        self.virtual_quote = virtual_quote
        self.virtual_token = virtual_token
        self.real_quote = real_quote
        if virtual_token > 0:
            self.price = virtual_quote / virtual_token
            if self.birth_price is None:
                self.birth_price = self.price
            if self.price > self.peak_price:
                self.peak_price = self.price


class SecondWaveBot:
    """Decides orders from hello/batch state; shared by harness and tests."""

    def __init__(self):
        self.hello = None
        self.caps = {}
        self.cash = 0
        self.positions = {}   # mint -> (token_amount, cost_lamports)
        self.pending = {}     # client_id -> order dict
        self.coins = {}
        self.touched = set()  # mints with an event or mark in this batch
        self.seq = -1
        self.slot = -1
        self._next_id = 1

    # -- state intake -----------------------------------------------------
    def on_hello(self, hello):
        self.hello = hello
        self.caps = hello.get("caps", {})
        self.cash = int(hello.get("capital", {}).get("lamports", 0))

    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def observe_event(self, event):
        mint = event.get("mint")
        if not mint:
            return
        slot = int(event.get("slot", self.slot))
        kind = event.get("event")
        self.touched.add(mint)
        coin = self._coin(mint, slot)
        if kind == "CreateEvent":
            coin.created_slot = slot
            coin.set_reserves(
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
                0,
            )
            coin.birth_price = coin.price
            coin.peak_price = coin.price
        elif kind == "TradeEvent":
            coin.set_reserves(
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
                int(event["real_quote_reserves"]),
            )
            coin.trades += 1
            coin.last_trade_slot = slot
            amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
            user = event.get("user", "")
            is_buy = bool(event.get("is_buy"))
            if is_buy and user:
                coin.buyers.add(user)
            coin.recent.append((slot, is_buy, amount, user))
            cutoff = slot - RECENT_SLOTS
            while coin.recent and coin.recent[0][0] < cutoff:
                coin.recent.popleft()
        elif kind == "CompleteEvent":
            coin.complete = True

    def observe_mark(self, mark):
        coin = self._coin(mark["mint"], int(mark.get("slot", self.slot)))
        coin.set_reserves(
            int(mark["virtual_quote_reserves"]),
            int(mark["virtual_token_reserves"]),
            int(mark["real_quote_reserves"]),
        )

    def apply_batch(self, batch):
        self.seq = int(batch["seq"])
        self.slot = int(batch["slot"])
        self.touched = set()
        for fill in batch.get("fills", []):
            order = self.pending.pop(fill.get("client_id"), None)
            # A rejected paper buy never opened a position, so the coin
            # may be reconsidered on a later batch instead of being
            # burned for the rest of the window by one refused order.
            if (order is not None and order["side"] == "buy"
                    and fill.get("status") == "rejected"):
                coin = self.coins.get(order["mint"])
                if coin is not None and order["mint"] not in self.positions:
                    coin.traded = False
                    coin.entry_slot = None
        account = batch.get("account", {})
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        self.positions = {
            p["mint"]: (int(p["token_amount"]), int(p["cost_lamports"]))
            for p in account.get("positions", [])
            if int(p["token_amount"]) > 0
        }
        for mark in batch.get("marks", []):
            self.observe_mark(mark)
        for event in batch.get("events", []):
            self.observe_event(event)

    # -- decisions --------------------------------------------------------
    def _client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid

    def _pending_mints(self, side):
        return {o["mint"] for o in self.pending.values() if o["side"] == side}

    def _exit_orders(self):
        orders = []
        selling = self._pending_mints("sell")
        for mint in sorted(self.positions):
            if mint in selling:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.price <= 0:
                continue
            tokens, cost = self.positions[mint]
            if cost <= 0 or tokens <= 0:
                continue
            mark_ratio = coin.price * tokens / cost
            if mark_ratio > coin.best_mark_ratio:
                coin.best_mark_ratio = mark_ratio
            held = self.slot - coin.entry_slot if coin.entry_slot is not None else 0
            reason = (
                mark_ratio >= TAKE_PROFIT
                or mark_ratio <= STOP_LOSS
                or (coin.best_mark_ratio >= TRAIL_ARM
                    and mark_ratio <= coin.best_mark_ratio * TRAIL_GIVEBACK)
                or held >= MAX_HOLD_SLOTS
                or self.slot - coin.last_trade_slot >= STALE_SLOTS
                or coin.real_quote < MIN_HOLD_REAL_QUOTE
            )
            if reason:
                orders.append({
                    "side": "sell",
                    "client_id": self._client_id(),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    def _entry_signal(self, coin):
        age = self.slot - coin.created_slot
        if not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
            return False
        if coin.complete or coin.traded or coin.birth_price in (None, 0):
            return False
        if not (MIN_REAL_QUOTE <= coin.real_quote <= MAX_REAL_QUOTE):
            return False
        if len(coin.buyers) < MIN_UNIQUE_BUYERS or coin.trades < MIN_TRADES:
            return False
        if coin.price < MIN_PRICE_VS_BIRTH * coin.birth_price:
            return False
        if coin.peak_price <= 0:
            return False
        pullback = coin.price / coin.peak_price
        if not (PULLBACK_MIN <= pullback <= PULLBACK_MAX):
            return False
        cutoff = self.slot - RECENT_SLOTS
        buy_sol = sell_sol = 0
        recent_buyers = set()
        for slot, is_buy, amount, user in coin.recent:
            if slot < cutoff:
                continue
            if is_buy:
                buy_sol += amount
                if user:
                    recent_buyers.add(user)
            else:
                sell_sol += amount
        if len(recent_buyers) < MIN_RECENT_BUYERS:
            return False
        if buy_sol - sell_sol < MIN_RECENT_NET:
            return False
        if sell_sol > 0 and buy_sol < MIN_RECENT_BUY_SELL_RATIO * sell_sol:
            return False
        return True

    def _entry_orders(self, budget):
        orders = []
        if budget <= 0:
            return orders
        max_positions = int(self.caps.get("max_open_positions", 5))
        committed = len(set(self.positions) | self._pending_mints("buy"))
        free_slots = max_positions - committed
        if free_slots <= 0:
            return orders
        cap_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        # Deterministic order: strongest recent net buying first, mint as tiebreak.
        candidates = []
        # Only coins that just traded can newly satisfy the second-wave
        # signal; scanning every known coin every slot would waste the
        # sandbox budget and change nothing.
        for mint in self.touched:
            coin = self.coins.get(mint)
            if coin is None or coin.mint in self.positions:
                continue
            if self._entry_signal(coin):
                cutoff = self.slot - RECENT_SLOTS
                net = sum(a if b else -a for s, b, a, _u in coin.recent if s >= cutoff)
                candidates.append((-net, coin.mint, coin))
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _neg_net, _mint, coin in candidates:
            if len(orders) >= budget or free_slots <= 0:
                break
            size_cap = coin.real_quote * cap_bps // 10_000
            stake = min(STAKE_LAMPORTS, size_cap * 9 // 10)
            if stake < MIN_STAKE_LAMPORTS:
                continue
            if self.cash < stake + 200_000:  # stake plus a fee cushion
                continue
            coin.traded = True
            coin.entry_slot = self.slot
            coin.best_mark_ratio = 1.0
            self.cash -= stake + 200_000
            orders.append({
                "side": "buy",
                "client_id": self._client_id(),
                "mint": coin.mint,
                "quote_lamports": str(stake),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free_slots -= 1
        return orders

    def decide(self):
        max_orders = int(self.caps.get("max_orders_per_batch", 16))
        orders = self._exit_orders()[:max_orders]
        orders += self._entry_orders(max_orders - len(orders))
        for order in orders:
            self.pending[order["client_id"]] = order
        return orders


def run(stdin=None, stdout=None):
    """Harness loop: hello, then batch -> reply, until done or EOF."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    bot = SecondWaveBot()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot.on_hello(message)
        elif kind == "batch":
            bot.apply_batch(message)
            orders = bot.decide()
            reply = {"type": "reply", "seq": bot.seq, "orders": orders}
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()
        elif kind == "done":
            break
    return bot


if __name__ == "__main__":
    run()
