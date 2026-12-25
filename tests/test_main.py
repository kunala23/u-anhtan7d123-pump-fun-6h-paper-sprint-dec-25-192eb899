"""Protocol smoke tests: hello -> batch -> reply, orders well-formed."""

import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import main  # noqa: E402

MINT = "FdfDYUcHRar4ezebmC7dbYvFLjoFK7ceUy5WzHzvpump"
HELLO = {
    "type": "hello",
    "protocol": "agent-fun/replay/v2",
    "seed": "1",
    "capital": {"lamports": "10000000000"},
    "caps": {
        "max_open_positions": 5,
        "max_order_bps_of_real_reserve": 100,
        "max_orders_per_batch": 16,
        "shorts": False,
        "leverage": False,
    },
    "latency_slots": 2,
    "fees": {
        "protocol_bps_fallback": 95,
        "creator_bps_fallback": 30,
        "base_fee_lamports": "5000",
        "priority_fee_lamports": "100000",
        "failed_tx_bps": 200,
    },
}


def batch(seq, slot, events, positions=None):
    return {
        "type": "batch",
        "seq": seq,
        "slot": slot,
        "fills": [],
        "account": {
            "cash_lamports": "10000000000",
            "positions": positions or [],
        },
        "marks": [],
        "events": events,
    }


def create(slot):
    return {
        "event": "CreateEvent",
        "mint": MINT,
        "slot": slot,
        "virtual_quote_reserves": "30000000000",
        "virtual_token_reserves": "1073000000000000",
        "real_token_reserves": "793100000000000",
    }


def trade(slot, user, quote_reserves, token_reserves, real_quote, amount=200_000_000):
    return {
        "event": "TradeEvent",
        "mint": MINT,
        "slot": slot,
        "user": user,
        "is_buy": True,
        "quote_amount": str(amount),
        "virtual_quote_reserves": str(quote_reserves),
        "virtual_token_reserves": str(token_reserves),
        "real_quote_reserves": str(real_quote),
        "real_token_reserves": "700000000000000",
    }


def test_empty_batch_replies_with_no_orders():
    bot = main.SecondWaveBot()
    bot.on_hello(HELLO)
    bot.apply_batch(batch(0, 100, []))
    assert bot.decide() == []


def test_second_wave_signal_buys_once():
    bot = main.SecondWaveBot()
    bot.on_hello(HELLO)
    bot.apply_batch(batch(0, 1000, [create(1000)]))
    assert bot.decide() == []
    # Price runs to ~2x birth, then pulls back to ~1.7x (85% of peak is
    # 1.7x): many distinct buyers, real quote 6 SOL, fresh buy breadth.
    events = []
    for i in range(30):
        events.append(trade(1100 + i, "buyer%02d" % i, 60_000_000_000,
                            900_000_000_000_000, 6_000_000_000))
    bot.apply_batch(batch(1, 1150, events))
    bot.decide()
    # Peak was set by those trades; now a pullback print with breadth.
    events = []
    for i in range(8):
        events.append(trade(1300 + i, "wave%02d" % i, 51_000_000_000,
                            950_000_000_000_000, 5_500_000_000,
                            amount=300_000_000))
    bot.apply_batch(batch(2, 1350, events))
    orders = bot.decide()
    buys = [o for o in orders if o["side"] == "buy"]
    assert len(buys) == 1, orders
    assert buys[0]["mint"] == MINT
    assert int(buys[0]["quote_lamports"]) >= 10_000_000
    # One entry per coin: the same signal again produces no second buy.
    bot.apply_batch(batch(3, 1400, events))
    assert [o for o in bot.decide() if o["side"] == "buy"] == []


def test_stop_loss_sells_position():
    bot = main.SecondWaveBot()
    bot.on_hello(HELLO)
    bot.apply_batch(batch(0, 1000, [create(1000)]))
    bot.decide()
    coin = bot.coins[MINT]
    coin.entry_slot = 1000
    coin.last_trade_slot = 1100
    # Mark far below cost: price*tokens/cost << STOP_LOSS.
    positions = [{
        "mint": MINT,
        "token_amount": "1000000000",
        "cost_lamports": "40000000",
    }]
    bot.apply_batch(batch(1, 1100, [trade(1100, "someone", 30_000_000_000,
                                         1_073_000_000_000_000, 900_000_000)],
                          positions=positions))
    orders = bot.decide()
    assert len(orders) == 1 and orders[0]["side"] == "sell", orders
    assert orders[0]["token_amount"] == "1000000000"


def test_stdio_loop_echoes_seq():
    lines = [json.dumps(HELLO), json.dumps(batch(7, 100, [])),
             json.dumps({"type": "done", "seq": 8,
                         "account": {"cash_lamports": "10000000000",
                                     "positions": []}})]
    out = io.StringIO()
    main.run(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies == [{"type": "reply", "seq": 7, "orders": []}]


if __name__ == "__main__":
    test_empty_batch_replies_with_no_orders()
    test_second_wave_signal_buys_once()
    test_stop_loss_sells_position()
    test_stdio_loop_echoes_seq()
    print("all tests passed")
