#!/usr/bin/env python3
"""Dec 16 pump.fun paper sprint: crowd-gated scalper.

Protocol, in one breath: JSON lines arrive on stdin.
A hello opens the run, then each batch carries the
slot, fresh trade events, price marks, our fills and
the paper account; we answer every batch with one
reply line holding at most sixteen orders, and a
done message ends the run.

Trading posture. Four seats, small tickets, fast
recycling, because the guardrail counts round trips
across at least twenty distinct mints and a bot
that falls in love with one coin fails it. A mint
earns a seat only when a crowd is already there:
eight trades from six different wallets inside the
last 130 slots, buyers outspending sellers by 2.4
to one, price between 1.12x and 2.0x of where we
first saw it, and five to forty SOL of real curve
reserves so the exit door is wide enough to use.
One wallet painting tape fails the wallet count;
a coin already up threefold fails the climb band;
a thin curve fails the reserves test. What remains
is momentum with witnesses.

Exits are mechanical, never hopeful: bank at plus
twenty-five percent, cut at minus sixteen, leave
after five hundred slots whatever the chart says,
leave at once if the curve completes, and leave
early when sellers start outspending buyers while
we are not winning -- that is the crowd walking
toward the door we also need.

Late in the run the crowd bar eases if the mint
count is behind, because meeting the guardrail by
trading beats missing it by being picky. Tickets
are capped at 0.16 SOL, at six tenths of a percent
of the curve, and at a tenth of our cash, whichever
is smallest, so no single coin can sink the book.
"""

# Revision: rewritten around a Desk/Coin split so the
# crowd test, exit test and sizing each read alone.
import json
import sys
from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000
TAPE_WINDOW = 130
MIN_TRADES = 8
MIN_WALLETS = 6
BUY_DOMINANCE = 2.4
CLIMB_FLOOR = 1.12
CLIMB_CEILING = 2.0
CURVE_FLOOR_SOL = 5.0
CURVE_CEILING_SOL = 40.0
TICKET_CAP_SOL = 0.16
CURVE_SHARE = 0.006
CASH_SHARE = 0.10
TAKE_PROFIT = 1.25
STOP_LOSS = 0.84
MAX_HOLD_SLOTS = 500
SEAT_COUNT = 4
EASE_FROM_SEQ = 11000
EASE_BELOW_MINTS = 15
CROWD_EXIT_AFTER = 90
CROWD_EXIT_RATIO = 1.3
MAX_ORDERS = 16


class Coin:
    """Everything we remember about one mint."""

    __slots__ = ("tape", "price", "curve_sol", "first_price", "graduated")

    def __init__(self):
        self.tape = deque()
        self.price = 0.0
        self.curve_sol = 0.0
        self.first_price = 0.0
        self.graduated = False

    def note_trade(self, slot, is_buy, sol, wallet):
        self.tape.append((slot, is_buy, sol, wallet))
        while self.tape and self.tape[0][0] < slot - TAPE_WINDOW:
            self.tape.popleft()

    def crowd(self):
        wallets = set()
        bought = 0.0
        sold = 0.0
        for _slot, is_buy, sol, wallet in self.tape:
            if is_buy:
                wallets.add(wallet)
                bought += sol
            else:
                sold += sol
        return len(self.tape), len(wallets), bought, sold


def spot_price(sol_side, token_side):
    return sol_side / token_side if token_side > 0 else 0.0


class Desk:
    def __init__(self):
        self.coins = {}
        self.entry_price = {}
        self.entry_slot = {}
        self.buy_pending = set()
        self.sell_pending = set()
        self.round_tripped = set()
        self.order_serial = 0

    def next_id(self, prefix):
        self.order_serial += 1
        return f"{prefix}{self.order_serial}"

    def coin(self, mint):
        return self.coins.setdefault(mint, Coin())

    def absorb(self, batch):
        slot = batch["slot"]
        for event in batch.get("events", []):
            mint = event.get("mint")
            if not mint:
                continue
            coin = self.coin(mint)
            kind = event.get("event")
            if kind == "CompleteEvent":
                coin.graduated = True
            elif kind == "TradeEvent":
                coin.note_trade(
                    slot,
                    bool(event["is_buy"]),
                    int(event["sol_amount"]) / LAMPORTS_PER_SOL,
                    event.get("user", ""),
                )
                coin.price = spot_price(
                    int(event["virtual_sol_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
                coin.curve_sol = (
                    int(event["real_sol_reserves"]) / LAMPORTS_PER_SOL
                )
                if coin.first_price == 0.0 and coin.price > 0:
                    coin.first_price = coin.price
        for mark in batch.get("marks", []):
            coin = self.coin(mark["mint"])
            fresh = spot_price(
                int(mark["virtual_quote_reserves"]),
                int(mark["virtual_token_reserves"]),
            )
            if fresh > 0:
                coin.price = fresh
            coin.curve_sol = (
                int(mark["real_quote_reserves"]) / LAMPORTS_PER_SOL
            )
        for fill in batch.get("fills", []):
            self.absorb_fill(fill)

    def absorb_fill(self, fill):
        mint = fill["mint"]
        filled = fill["status"] == "filled"
        if fill["side"] == "buy":
            self.buy_pending.discard(mint)
            if filled:
                self.round_tripped.add(mint)
            else:
                self.entry_price.pop(mint, None)
                self.entry_slot.pop(mint, None)
        else:
            self.sell_pending.discard(mint)
            if filled:
                self.entry_price.pop(mint, None)
                self.entry_slot.pop(mint, None)

    def should_exit(self, mint, slot):
        coin = self.coins.get(mint)
        age = slot - self.entry_slot.get(mint, slot)
        if age >= MAX_HOLD_SLOTS:
            return True
        if coin is None:
            return False
        if coin.graduated:
            return True
        basis = self.entry_price.get(mint, 0.0)
        if basis <= 0 or coin.price <= 0:
            return False
        move = coin.price / basis
        if move >= TAKE_PROFIT or move <= STOP_LOSS:
            return True
        if age > CROWD_EXIT_AFTER and move < 1.02:
            _trades, _wallets, bought, sold = coin.crowd()
            if sold > bought * CROWD_EXIT_RATIO:
                return True
        return False

    def entry_bar(self, seq):
        behind = seq > EASE_FROM_SEQ and len(self.round_tripped) < EASE_BELOW_MINTS
        if behind:
            return 6, 5, 1.9
        return MIN_TRADES, MIN_WALLETS, BUY_DOMINANCE

    def candidates(self, held, seq):
        need_trades, need_wallets, dominance = self.entry_bar(seq)
        ranked = []
        for mint, coin in self.coins.items():
            if coin.graduated or mint in held or mint in self.buy_pending:
                continue
            if not CURVE_FLOOR_SOL <= coin.curve_sol <= CURVE_CEILING_SOL:
                continue
            trades, wallets, bought, sold = coin.crowd()
            if trades < need_trades or wallets < need_wallets:
                continue
            if bought < dominance * max(sold, 0.05):
                continue
            if coin.first_price <= 0 or coin.price <= 0:
                continue
            climb = coin.price / coin.first_price
            if not CLIMB_FLOOR <= climb <= CLIMB_CEILING:
                continue
            strength = wallets * bought / max(sold, 0.05)
            ranked.append((strength, mint, coin))
        ranked.sort(key=lambda item: -item[0])
        return ranked

    def decide(self, batch):
        slot = batch["slot"]
        seq = batch["seq"]
        account = batch.get("account", {})
        cash_sol = int(account.get("cash_lamports", "0")) / LAMPORTS_PER_SOL
        held = {pos["mint"]: pos for pos in account.get("positions", [])}
        orders = []

        for mint, pos in held.items():
            if mint in self.sell_pending:
                continue
            if not self.should_exit(mint, slot):
                continue
            if int(pos["token_amount"]) <= 0:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.next_id("x"),
                "mint": mint,
                "token_amount": pos["token_amount"],
                "max_slippage_bps": 1000,
            })
            self.sell_pending.add(mint)

        free_seats = SEAT_COUNT - len(held) - len(self.buy_pending)
        for _strength, mint, coin in self.candidates(held, seq):
            if free_seats <= 0 or len(orders) >= MAX_ORDERS:
                break
            ticket = min(
                TICKET_CAP_SOL,
                coin.curve_sol * CURVE_SHARE,
                cash_sol * CASH_SHARE,
            )
            if ticket < 0.03:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_id("b"),
                "mint": mint,
                "quote_lamports": str(int(ticket * LAMPORTS_PER_SOL)),
                "max_slippage_bps": 700,
            })
            self.buy_pending.add(mint)
            self.entry_price[mint] = coin.price
            self.entry_slot[mint] = slot
            cash_sol -= ticket
            free_seats -= 1

        return {"type": "reply", "seq": seq, "orders": orders[:MAX_ORDERS]}


def main():
    desk = Desk()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "batch":
            desk.absorb(message)
            sys.stdout.write(json.dumps(desk.decide(message)) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
