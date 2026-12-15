#!/usr/bin/env python3
"""Dip-buy bounce guard for the agent-fun/replay/v2 paper-trading harness.

Protocol in one paragraph: the harness sends a hello line, then one batch
line per slot (events, marks, fills, account), and this bot answers every
batch with exactly one reply line holding its orders for that slot.  It is
fully deterministic: no clock, no network, no randomness, and every tie is
broken by mint address, so two executions produce identical orders.

Strategy, capital preservation first:
  * Only buy a coin that already traded, ran up, then dipped 10-45% from
    its peak while real SOL reserves are still meaningful (1.5-70 SOL).
  * Require a small rebound off the recent low plus buy flow that is not
    being overwhelmed by sells, so we are not catching a falling knife.
  * Small stakes (about 0.03-0.12 SOL, never above the per-order cap),
    at most five open positions, one entry per coin, ever.
  * Exit ladder: sell half into strength, let the rest run behind a
    trailing stop, hard stop on a failed bounce, and a time stop so
    capital rotates across at least twenty distinct coins.
  * Late in the window the dip requirement relaxes just enough to make
    sure the twenty-coin round-trip guardrail is met with tiny stakes.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
FEE_KEEP = 0.9875          # proceeds kept after ~125 bps of trading fees
MIN_STAKE = 25_000_000     # 0.025 SOL: safely above the 0.01 round-trip bar
MAX_STAKE = 120_000_000    # 0.12 SOL per coin, whatever the cap allows
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1500
STOP_SLIPPAGE_BPS = 3000


class Coin:
    __slots__ = (
        "mint", "created_slot", "first_slot", "complete", "vq", "vt",
        "real_quote", "peak", "trades", "buyers", "flow", "history",
        "last_trade_slot", "entered", "entry_slot", "peak_since_entry",
        "partial_done",
    )

    def __init__(self, mint, slot, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.first_slot = slot
        self.complete = False
        self.vq = 0
        self.vt = 0
        self.real_quote = 0
        self.peak = 0.0
        self.trades = 0
        self.buyers = set()
        self.flow = deque(maxlen=48)      # (slot, is_buy, lamports)
        self.history = deque(maxlen=96)   # (slot, price)
        self.last_trade_slot = slot
        self.entered = False
        self.entry_slot = -1
        self.peak_since_entry = 0.0
        self.partial_done = False

    def price(self):
        if self.vt <= 0 or self.vq <= 0:
            return 0.0
        return self.vq / self.vt


class Bot:
    def __init__(self, hello):
        self.caps = hello.get("caps", {})
        self.max_positions = int(self.caps.get("max_open_positions", 5))
        self.max_orders = int(self.caps.get("max_orders_per_batch", 16))
        self.max_order_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        fees = hello.get("fees", {})
        self.tx_fee = int(fees.get("base_fee_lamports", 5000)) + int(
            fees.get("priority_fee_lamports", 100000))
        self.cash = int(hello.get("capital", {}).get("lamports", 0))
        self.positions = {}   # mint -> (token_amount, cost_lamports)
        self.pending = {}     # client_id -> (side, mint, quote_lamports)
        self.coins = {}
        self.first_slot = None
        self.slot = -1
        self.next_id = 1
        self.entered_count = 0

    # -- state updates -------------------------------------------------
    def coin(self, mint, slot, created_slot=None):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot, created_slot)
            self.coins[mint] = c
        elif created_slot is not None and c.created_slot is None:
            c.created_slot = created_slot
        return c

    def apply_batch(self, batch):
        self.slot = int(batch["slot"])
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch.get("fills", []):
            sent = self.pending.pop(fill.get("client_id"), None)
            # A refused buy never opened a position: free the coin again so
            # one rejection cannot burn a distinct-coin slot for the run.
            if sent is not None and sent[0] == "buy" and fill.get("status") != "filled":
                coin = self.coins.get(sent[1])
                if coin is not None and coin.entered:
                    coin.entered = False
                    coin.entry_slot = -1
                    self.entered_count = max(0, self.entered_count - 1)
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for p in account.get("positions", []):
            tokens = int(p.get("token_amount", 0))
            if tokens > 0:
                self.positions[p["mint"]] = (tokens, int(p.get("cost_lamports", 0)))
        for mark in batch.get("marks", []):
            c = self.coin(mark["mint"], int(mark.get("slot", self.slot)))
            self._reserves(c, mark)
        touched = []
        for event in batch.get("events", []):
            mint = event["mint"]
            slot = int(event.get("slot", self.slot))
            kind = event.get("event")
            if kind == "CreateEvent":
                c = self.coin(mint, slot, created_slot=slot)
                self._reserves(c, event)
                c.real_quote = 0
            elif kind == "TradeEvent":
                c = self.coin(mint, slot)
                self._reserves(c, event)
                c.trades += 1
                c.last_trade_slot = slot
                is_buy = bool(event.get("is_buy"))
                amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                c.flow.append((slot, is_buy, amount))
                if is_buy and event.get("user"):
                    c.buyers.add(event["user"])
                price = c.price()
                if price > 0:
                    c.history.append((slot, price))
                    if price > c.peak:
                        c.peak = price
                    if c.entered and price > c.peak_since_entry:
                        c.peak_since_entry = price
            else:  # CompleteEvent or anything else terminal
                c = self.coin(mint, slot)
                c.complete = True
            touched.append(mint)
        return touched

    @staticmethod
    def _reserves(c, msg):
        if msg.get("virtual_quote_reserves") is not None:
            c.vq = int(msg["virtual_quote_reserves"])
        if msg.get("virtual_token_reserves") is not None:
            c.vt = int(msg["virtual_token_reserves"])
        if msg.get("real_quote_reserves") is not None:
            c.real_quote = int(msg["real_quote_reserves"])

    # -- helpers -------------------------------------------------------
    def pending_mints(self, side=None):
        return {mint for (s, mint, _q) in self.pending.values()
                if side is None or s == side}

    def free_cash(self):
        free = self.cash
        for side, _mint, quote in self.pending.values():
            free -= self.tx_fee
            if side == "buy":
                free -= quote
        return free

    def order(self, side, mint, amount_key, amount, slippage):
        cid = "o%d" % self.next_id
        self.next_id += 1
        self.pending[cid] = (side, mint, amount if side == "buy" else 0)
        return {"side": side, "client_id": cid, "mint": mint,
                amount_key: str(amount), "max_slippage_bps": slippage}

    # -- exits ---------------------------------------------------------
    def exits(self):
        orders = []
        selling = self.pending_mints("sell")
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            if mint in selling:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete:
                continue
            tokens, cost = self.positions[mint]
            price = c.price()
            if price <= 0 or cost <= 0 or tokens <= 0:
                continue
            gain = price * FEE_KEEP / (cost / tokens) - 1.0
            held = self.slot - c.entry_slot if c.entry_slot >= 0 else 0
            stale = self.slot - c.last_trade_slot
            peak_gain = 0.0
            if c.peak_since_entry > 0:
                peak_gain = c.peak_since_entry * FEE_KEEP / (cost / tokens) - 1.0
            reason = None
            fraction = 1.0
            if gain <= -0.13:
                reason = "stop"
            elif peak_gain >= 0.22 and gain <= peak_gain - 0.12:
                reason = "trail"
            elif not c.partial_done and gain >= 0.16:
                reason, fraction = "ladder", 0.5
            elif c.partial_done and gain >= 0.45:
                reason = "target"
            elif held >= 2400:
                reason = "time"
            elif held >= 500 and stale >= 500:
                reason = "stale"
            if reason is None:
                continue
            amount = tokens if fraction >= 1.0 else max(1, tokens // 2)
            slippage = STOP_SLIPPAGE_BPS if reason in ("stop", "stale") else SELL_SLIPPAGE_BPS
            if fraction < 1.0:
                c.partial_done = True
            orders.append(self.order("sell", mint, "token_amount", amount, slippage))
        return orders

    # -- entries -------------------------------------------------------
    def candidate(self, c):
        """Return (score, stake) if this coin is a buyable dip, else None."""
        if c.complete or c.entered or c.mint in self.positions:
            return None
        if c.mint in self.pending_mints():
            return None
        price = c.price()
        if price <= 0 or c.peak <= 0:
            return None
        born = c.created_slot if c.created_slot is not None else c.first_slot
        age = self.slot - born
        if age < 30 or age > 9000:
            return None
        if not (3 * SOL // 2 <= c.real_quote <= 70 * SOL):
            return None
        elapsed = self.slot - (self.first_slot or self.slot)
        late = elapsed > 20000 and self.entered_count < 22
        very_late = elapsed > 40000 and self.entered_count < 22
        min_trades = 6 if late else 10
        min_buyers = 3 if late else 5
        if c.trades < min_trades or len(c.buyers) < min_buyers:
            return None
        dip = 1.0 - price / c.peak
        min_dip = 0.04 if very_late else (0.06 if late else 0.10)
        if dip < min_dip or dip > 0.45:
            return None
        recent = [p for (s, p) in c.history if self.slot - s <= 350]
        if len(recent) < 4:
            return None
        low, high = min(recent), max(recent)
        if low <= 0 or high / low > 2.4:
            return None
        rebound = price / low - 1.0
        min_rebound = 0.004 if late else 0.015
        if rebound < min_rebound or rebound > 0.28:
            return None
        buy_vol = sell_vol = 0
        buys = 0
        for s, is_buy, amount in c.flow:
            if self.slot - s > 300:
                continue
            if is_buy:
                buy_vol += amount
                buys += 1
            else:
                sell_vol += amount
        if buys < 3 or buy_vol < 0.85 * sell_vol:
            return None
        cap = c.real_quote * self.max_order_bps // 10000
        if cap < MIN_STAKE:
            return None
        stake = int(SOL * (0.055 + min(dip, 0.35) * 0.18))
        if very_late:
            stake = min(stake, 35_000_000)
        stake = min(stake, MAX_STAKE, cap)
        if stake < MIN_STAKE:
            return None
        flow_ratio = buy_vol / max(1, buy_vol + sell_vol)
        score = dip * 2.0 + min(rebound, 0.2) + flow_ratio * 0.5 - (high / low - 1.0) * 0.15
        return score, stake

    def entries(self, touched, orders):
        committed = set(self.positions) | self.pending_mints("buy")
        slots_free = self.max_positions - len(committed)
        if slots_free <= 0:
            return orders
        seen = set()
        ranked = []
        for mint in touched:
            if mint in seen:
                continue
            seen.add(mint)
            c = self.coins.get(mint)
            if c is None:
                continue
            found = self.candidate(c)
            if found is not None:
                ranked.append((-found[0], mint, found[1]))
        ranked.sort()
        free = self.free_cash()
        for _neg_score, mint, stake in ranked:
            if slots_free <= 0 or len(orders) >= self.max_orders:
                break
            if free < stake + self.tx_fee + SOL // 2:  # keep a cash buffer
                break
            c = self.coins[mint]
            c.entered = True
            c.entry_slot = self.slot
            c.peak_since_entry = c.price()
            c.partial_done = False
            self.entered_count += 1
            orders.append(self.order("buy", mint, "quote_lamports", stake,
                                     BUY_SLIPPAGE_BPS))
            free -= stake + self.tx_fee
            slots_free -= 1
        return orders

    def prune(self):
        if len(self.coins) < 4000:
            return
        keep = set(self.positions) | self.pending_mints()
        for mint in list(self.coins):
            c = self.coins[mint]
            if mint not in keep and self.slot - c.last_trade_slot > 9000:
                del self.coins[mint]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            touched = bot.apply_batch(msg)
            orders = bot.entries(touched, bot.exits())
            bot.prune()
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
