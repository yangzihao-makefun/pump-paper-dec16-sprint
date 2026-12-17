#!/usr/bin/env python3
"""Pump.fun 6H Paper Sprint bot, Dec 16 edition.

Wire format: JSON lines in -- a hello, then one
batch per slot with events, marks, fills and the
paper account; one reply line of orders per batch;
done ends the run.

Posture for this heat: trade more, smaller. The
guardrail wants round trips on at least 20 distinct
mints, so four seats, tickets capped at 0.16 SOL,
and exits that recycle seats -- bank at +25%, cut
at -16%, maximum hold 500 slots. Entry still needs
a real crowd: 8 trades from 6 wallets inside 130
slots, buy flow at least 2.4x sell flow, because a
single wallet painting tape is how paper bots
donate. Climb band 1.12x to 2.0x from first sight:
proof of life without buying the top of somebody
else's exit. Curve size 5 to 40 SOL of real
reserves: deep enough to leave, young enough to
move. Late easing: if fewer than 15 mints have
traded by seq 11000, the crowd bar drops so the
20-mint guardrail is met by trading, not hoping.
Crowd-exit after 90 slots when sellers outspend
buyers 1.3x and the position is not winning.
"""

import json
import sys
from collections import deque

# Revision: easing threshold moved earlier so the
# 20-mint guardrail is met by trading, not hoping.
LAMPORTS = 1_000_000_000
WINDOW = 130
NEED_TRADES = 8
NEED_WALLETS = 6
FLOW_RATIO = 2.4
CLIMB_MIN = 1.12
CLIMB_MAX = 2.0
CURVE_MIN = 5.0
CURVE_MAX = 40.0
TICKET = 0.16
CURVE_FRACTION = 0.006
BANK_AT = 1.25
CUT_AT = 0.84
HOLD_LIMIT = 500
SEATS = 4
EASE_AFTER = 11000


class Mint:
    __slots__ = ("tape", "price", "curve", "first_price", "complete")

    def __init__(self):
        self.tape = deque()
        self.price = 0.0
        self.curve = 0.0
        self.first_price = 0.0
        self.complete = False


def price_of(sol_side, token_side):
    return sol_side / token_side if token_side > 0 else 0.0


class SprintBot:
    def __init__(self):
        self.mints = {}
        self.basis = {}
        self.bought_at = {}
        self.buying = set()
        self.selling = set()
        self.traded = set()
        self.serial = 0

    def client_id(self, kind):
        self.serial += 1
        return "%s%d" % (kind, self.serial)

    def ingest(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            coin = self.mints.setdefault(mint, Mint())
            if ev.get("event") == "CompleteEvent":
                coin.complete = True
                continue
            if ev.get("event") != "TradeEvent":
                continue
            coin.tape.append((slot, bool(ev["is_buy"]),
                              int(ev["sol_amount"]) / LAMPORTS,
                              ev.get("user", "")))
            coin.price = price_of(int(ev["virtual_sol_reserves"]),
                                  int(ev["virtual_token_reserves"]))
            coin.curve = int(ev["real_sol_reserves"]) / LAMPORTS
            if coin.first_price == 0.0 and coin.price > 0:
                coin.first_price = coin.price
            while coin.tape and coin.tape[0][0] < slot - WINDOW:
                coin.tape.popleft()
        for mark in batch.get("marks", []):
            coin = self.mints.setdefault(mark["mint"], Mint())
            fresh = price_of(int(mark["virtual_quote_reserves"]),
                             int(mark["virtual_token_reserves"]))
            if fresh > 0:
                coin.price = fresh
            coin.curve = int(mark["real_quote_reserves"]) / LAMPORTS
        for fill in batch.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.buying.discard(mint)
                if fill["status"] == "filled":
                    self.traded.add(mint)
                else:
                    self.basis.pop(mint, None)
                    self.bought_at.pop(mint, None)
            else:
                self.selling.discard(mint)
                if fill["status"] == "filled":
                    self.basis.pop(mint, None)
                    self.bought_at.pop(mint, None)

    @staticmethod
    def flow(coin):
        wallets, bought, sold = set(), 0.0, 0.0
        for _, is_buy, sol, user in coin.tape:
            if is_buy:
                wallets.add(user)
                bought += sol
            else:
                sold += sol
        return len(coin.tape), len(wallets), bought, sold

    def act(self, batch):
        slot, seq = batch["slot"], batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / LAMPORTS
        held = {p["mint"]: p for p in account.get("positions", [])}
        orders = []
        for mint, pos in held.items():
            if mint in self.selling:
                continue
            coin = self.mints.get(mint)
            age = slot - self.bought_at.get(mint, slot)
            leave = age >= HOLD_LIMIT
            if coin is not None and coin.complete:
                leave = True
            basis = self.basis.get(mint, 0.0)
            if coin is not None and basis > 0 and coin.price > 0:
                move = coin.price / basis
                if move >= BANK_AT or move <= CUT_AT:
                    leave = True
                _, _, bought, sold = self.flow(coin)
                if age > 90 and sold > bought * 1.3 and move < 1.02:
                    leave = True
            if leave and int(pos["token_amount"]) > 0:
                orders.append({"side": "sell",
                               "client_id": self.client_id("x"),
                               "mint": mint,
                               "token_amount": pos["token_amount"],
                               "max_slippage_bps": 1000})
                self.selling.add(mint)
        eased = seq > EASE_AFTER and len(self.traded) < 15
        need_trades = 6 if eased else NEED_TRADES
        need_wallets = 5 if eased else NEED_WALLETS
        ratio = 1.9 if eased else FLOW_RATIO
        free_seats = SEATS - len(held) - len(self.buying)
        candidates = []
        for mint, coin in self.mints.items():
            if coin.complete or mint in held or mint in self.buying:
                continue
            if not (CURVE_MIN <= coin.curve <= CURVE_MAX):
                continue
            trades, wallets, bought, sold = self.flow(coin)
            if trades < need_trades or wallets < need_wallets:
                continue
            if bought < ratio * max(sold, 0.05):
                continue
            if coin.first_price <= 0 or coin.price <= 0:
                continue
            if not (CLIMB_MIN <= coin.price / coin.first_price <= CLIMB_MAX):
                continue
            candidates.append((wallets * bought / max(sold, 0.05), mint, coin))
        candidates.sort(key=lambda item: -item[0])
        for _, mint, coin in candidates:
            if free_seats <= 0 or len(orders) >= 16:
                break
            ticket = min(TICKET, coin.curve * CURVE_FRACTION, cash * 0.10)
            if ticket < 0.03:
                continue
            orders.append({"side": "buy",
                           "client_id": self.client_id("b"),
                           "mint": mint,
                           "quote_lamports": str(int(ticket * LAMPORTS)),
                           "max_slippage_bps": 700})
            self.buying.add(mint)
            self.basis[mint] = coin.price
            self.bought_at[mint] = slot
            cash -= ticket
            free_seats -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def run():
    bot = SprintBot()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("type") == "batch":
            bot.ingest(message)
            sys.stdout.write(json.dumps(bot.act(message)) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break


if __name__ == "__main__":
    run()
