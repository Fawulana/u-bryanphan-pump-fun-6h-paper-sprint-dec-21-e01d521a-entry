"""Selective established-runner momentum bot for the pump.fun 6h paper replay.

Strategy
--------
Main lane: only buy coins that have already attracted real money and a broad
buyer base -- real quote reserves >= 16 SOL (so the 1%-of-reserve order cap
allows a meaningful stake), at least 15 distinct buyers, price within 8% of
its all-time peak and 1.15x-4x its creation price, creator has not dumped,
and buy volume dominates sell volume (>=73% of flow) over the trailing
240 seconds. Stake is the order cap (1% of real reserves, 2% safety margin)
bounded to 0.35 SOL. Entries carry a tight 75 bps slippage limit: an order
that would fill after the price ran during the 2-slot latency is rejected
for free and retried while the signal holds, so fills happen on pauses or
dips inside an uptrend rather than at the top of a spike.

Exits are mechanical: +38% take-profit, -32% stop-loss, a 16% trailing stop
once up 35%, a creator-dump exit, a 15-minute time stop when not up at
least 4%, a 45-minute hard hold cap, and a stale-coin exit to recycle the
five position slots.

Guardrail lane: the competition requires round trips of >=0.01 SOL on at
least 20 distinct coins. A pacing check compares completed round trips
against elapsed window time; when behind pace, small 0.015 SOL trades on
liquid coins with non-negative flow top up the count. These use the same
exit rules, so the lane costs little and occasionally catches a runner.

Deterministic, offline, standard library only. Speaks agent-fun/replay/v2:
one JSON reply per batch on stdout, echoing the batch seq.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
TX_FEE = 105_000  # base + priority, lamports

# --- main-lane entry gates ---
AGE_MIN = 20            # seconds since creation
AGE_MAX = 3600
RQ_MIN = 16.0           # SOL of real quote reserves
RQ_MAX = 80.0
FLOW_WIN = 240          # seconds of trailing flow
FLOW_RATIO = 0.73       # buy share of trailing volume
FLOW_BUY_MIN = 1.5      # SOL of trailing buy volume
FLOW_TRADES_MIN = 6
BUYERS_MIN = 15         # distinct buyers since creation
MULT_MIN = 1.15         # price vs creation price
MULT_MAX = 4.0
DD_FROM_PEAK_MAX = 0.08
CREATOR_SELL_MAX = 0.5  # SOL the creator may have sold
STAKE_MAX = 0.35        # SOL
STAKE_MIN = 0.03
SLIP_BUY_BPS = 75
MAX_ENTRIES_PER_MINT = 2
COOLDOWN = 300          # seconds after an exit before re-entry
RETRY_MAX = 25

# --- exits ---
TAKE_PROFIT = 0.38
STOP_LOSS = 0.32
TRAIL_ACT = 0.35        # gain that arms the trailing stop
TRAIL = 0.16            # give-back from peak that triggers it
HOLD_MAX = 2700         # seconds, hard cap
TIME_STOP = 900         # seconds; exit if gain below TIME_MIN_GAIN
TIME_MIN_GAIN = 0.04
STALE = 420             # seconds without a trade
CREATOR_SELL_EXIT = 0.3  # SOL creator sale in one batch
SLIP_SELL_BPS = 5000

# --- guardrail lane ---
MIN_RT_LAMPORTS = 10_000_000  # 0.01 SOL: smallest buy that counts as a round trip
GR_TARGET = 25          # distinct round trips to pace toward (minimum is 20)
GR_STAKE = 0.015        # SOL
GR_RQ_MIN = 2.0
WINDOW_SEC = 21600      # 6h final window


class Coin:
    __slots__ = ("create_ts", "creator", "price", "p0", "peak", "rq",
                 "last_ts", "buyers", "trades", "creator_sold", "complete")

    def __init__(self, ts, creator, price):
        self.create_ts = ts
        self.creator = creator
        self.price = price
        self.p0 = price
        self.peak = price
        self.rq = 0.0
        self.last_ts = ts
        self.buyers = set()
        self.trades = deque()  # (ts, is_buy, sol, user)
        self.creator_sold = 0.0
        self.complete = False


class Bot:
    def __init__(self):
        self.coins = {}
        self.t0 = None
        self.last_ts = 0
        self.cid = 0
        self.held = {}          # mint -> entry bookkeeping
        self.pending_buy = {}   # mint -> {attempts, lane, retry}
        self.pending_sell = set()
        self.entries = {}       # mint -> filled buy count
        self.last_exit = {}     # mint -> ts
        self.rt_done = set()    # mints with a completed >=0.01 SOL round trip
        self.buy_size = {}      # mint -> last filled buy, lamports

    def _order(self, side, mint, amount, slip):
        self.cid += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        return {"side": side, "client_id": "o%d" % self.cid, "mint": mint,
                key: str(int(amount)), "max_slippage_bps": int(slip)}

    def _flow(self, coin, ts, win):
        bv = sv = 0.0
        nb = ns = 0
        cut = ts - win
        for (t, is_buy, sol, _user) in coin.trades:
            if t < cut:
                continue
            if is_buy:
                bv += sol
                nb += 1
            else:
                sv += sol
                ns += 1
        return bv, sv, nb, ns

    def _signal(self, coin, ts):
        """Return (score, stake_sol) for a main-lane entry, or None."""
        age = ts - coin.create_ts
        if age < AGE_MIN or age > AGE_MAX:
            return None
        if coin.rq < RQ_MIN or coin.rq > RQ_MAX:
            return None
        if len(coin.buyers) < BUYERS_MIN:
            return None
        if coin.creator_sold > CREATOR_SELL_MAX:
            return None
        mult = coin.price / coin.p0 if coin.p0 else 0.0
        if mult < MULT_MIN or mult > MULT_MAX:
            return None
        if coin.price < coin.peak * (1.0 - DD_FROM_PEAK_MAX):
            return None
        bv, sv, nb, ns = self._flow(coin, ts, FLOW_WIN)
        if bv < FLOW_BUY_MIN or nb + ns < FLOW_TRADES_MIN:
            return None
        ratio = bv / (bv + sv + 1e-9)
        if ratio < FLOW_RATIO:
            return None
        stake = min(STAKE_MAX, 0.01 * coin.rq * 0.98)
        if stake < STAKE_MIN:
            return None
        score = bv * ratio + 0.1 * len(coin.buyers)
        return score, stake

    def _guardrail_ok(self, coin, ts):
        age = ts - coin.create_ts
        if age < 30 or age > 7200:
            return False
        if coin.rq < GR_RQ_MIN or coin.rq > RQ_MAX:
            return False
        if coin.creator_sold > 1.0:
            return False
        bv, sv, nb, ns = self._flow(coin, ts, 180)
        if nb + ns < 4 or bv < 0.5:
            return False
        if bv / (bv + sv + 1e-9) < 0.45:
            return False
        return True

    def on_batch(self, batch):
        events = batch.get("events") or []
        fills = batch.get("fills") or []
        account = batch.get("account") or {}
        cash = int(account.get("cash_lamports") or 0)
        positions = {}
        for pos in account.get("positions") or []:
            tokens = int(pos.get("token_amount") or 0)
            if tokens > 0:
                positions[pos["mint"]] = tokens

        ts = self.last_ts
        if events:
            try:
                ts = int(events[0].get("timestamp") or ts)
            except (TypeError, ValueError):
                pass
        self.last_ts = ts
        if self.t0 is None:
            self.t0 = ts
        elapsed = ts - self.t0

        # --- fills: update position bookkeeping ---
        for f in fills:
            mint = f.get("mint")
            if mint is None:
                continue
            if f.get("side") == "buy":
                pend = self.pending_buy.pop(mint, None)
                if f.get("status") == "filled":
                    tokens = int(f.get("token_amount") or 0)
                    paid = int(f.get("quote_lamports") or 0)
                    self.buy_size[mint] = paid
                    if mint in self.held and tokens > 0:
                        h = self.held[mint]
                        h["tokens"] += tokens
                        h["cost"] += paid
                        h["entry_price"] = h["cost"] / h["tokens"]
                    elif tokens > 0:
                        self.held[mint] = {
                            "entry_price": paid / tokens,
                            "entry_ts": ts,
                            "peak": paid / tokens,
                            "cost": paid,
                            "tokens": tokens,
                            "lane": pend["lane"] if pend else "main",
                        }
                    self.entries[mint] = self.entries.get(mint, 0) + 1
                elif pend is not None:
                    pend["attempts"] += 1
                    if pend["attempts"] <= RETRY_MAX:
                        pend["retry"] = True
                        self.pending_buy[mint] = pend
            else:
                self.pending_sell.discard(mint)
                if f.get("status") == "filled" and mint not in positions:
                    if self.buy_size.get(mint, 0) >= MIN_RT_LAMPORTS:
                        self.rt_done.add(mint)
                    self.held.pop(mint, None)
                    self.last_exit[mint] = ts
        # force closes (completion / flatten) arrive without our order
        for mint in list(self.held.keys()):
            if mint not in positions and mint not in self.pending_sell:
                if self.buy_size.get(mint, 0) >= MIN_RT_LAMPORTS:
                    self.rt_done.add(mint)
                self.held.pop(mint, None)
                self.last_exit[mint] = ts

        # --- events: update coin statistics ---
        traded = []
        creator_sell_now = {}
        for e in events:
            kind = e.get("event")
            mint = e.get("mint")
            if mint is None:
                continue
            if kind == "CreateEvent":
                vq = int(e.get("virtual_quote_reserves") or 0)
                vt = int(e.get("virtual_token_reserves") or 0)
                price = vq / vt if vt else 0.0
                ets = int(e.get("timestamp") or ts)
                self.coins[mint] = Coin(ets, e.get("creator"), price)
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                vq = int(e.get("virtual_quote_reserves") or 0)
                vt = int(e.get("virtual_token_reserves") or 0)
                if vt:
                    coin.price = vq / vt
                coin.rq = int(e.get("real_quote_reserves") or 0) / SOL
                ets = int(e.get("timestamp") or ts)
                coin.last_ts = ets
                if coin.price > coin.peak:
                    coin.peak = coin.price
                sol = int(e.get("sol_amount") or 0) / SOL
                is_buy = bool(e.get("is_buy"))
                user = e.get("user")
                coin.trades.append((ets, is_buy, sol, user))
                if is_buy:
                    coin.buyers.add(user)
                if user is not None and user == coin.creator and not is_buy:
                    coin.creator_sold += sol
                    creator_sell_now[mint] = creator_sell_now.get(mint, 0.0) + sol
                traded.append(mint)
                cut = ets - FLOW_WIN - 60
                while coin.trades and coin.trades[0][0] < cut:
                    coin.trades.popleft()
            elif kind == "CompleteEvent":
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True

        orders = []
        committed = len([m for m in self.held if m in positions]) + len(
            [m for m, v in self.pending_buy.items()
             if not v.get("retry") and m not in positions])

        # --- exits ---
        for mint, h in list(self.held.items()):
            if mint not in positions or mint in self.pending_sell:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            price = coin.price
            if price > h["peak"]:
                h["peak"] = price
            entry = h["entry_price"]
            gain = price / entry - 1.0 if entry else 0.0
            held_for = ts - h["entry_ts"]
            reason = None
            if creator_sell_now.get(mint, 0.0) >= CREATOR_SELL_EXIT:
                reason = "creator"
            elif gain >= TAKE_PROFIT:
                reason = "tp"
            elif gain <= -STOP_LOSS:
                reason = "sl"
            elif (h["peak"] >= entry * (1.0 + TRAIL_ACT)
                  and price <= h["peak"] * (1.0 - TRAIL)):
                reason = "trail"
            elif held_for >= HOLD_MAX:
                reason = "hold_max"
            elif held_for >= TIME_STOP and gain < TIME_MIN_GAIN:
                reason = "time"
            elif ts - coin.last_ts >= STALE and held_for >= 120:
                reason = "stale"
            if reason is not None:
                orders.append(self._order("sell", mint, positions[mint],
                                           SLIP_SELL_BPS))
                self.pending_sell.add(mint)

        # --- entries ---
        slots_free = 5 - committed
        if slots_free > 0 and elapsed < WINDOW_SEC - 600:
            frac = elapsed / WINDOW_SEC
            pace = GR_TARGET * min(1.0, frac * 1.6 + 0.15)
            have = len(self.rt_done) + len(
                [m for m in self.held if self.buy_size.get(m, 0) >= MIN_RT_LAMPORTS])
            gr_needed = have < pace
            cands = []
            seen = set()
            for mint in traded:
                if mint in seen:
                    continue
                seen.add(mint)
                if mint in positions or mint in self.pending_sell:
                    continue
                pend = self.pending_buy.get(mint)
                if pend is not None and not pend.get("retry"):
                    continue
                if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                    continue
                if ts - self.last_exit.get(mint, -10 ** 9) < COOLDOWN:
                    continue
                coin = self.coins[mint]
                if coin.complete:
                    continue
                sig = self._signal(coin, ts)
                if sig is not None:
                    cands.append((sig[0], mint, sig[1], "main"))
                elif gr_needed and mint not in self.rt_done:
                    if self._guardrail_ok(coin, ts):
                        cands.append((0.0, mint, GR_STAKE, "gr"))
            cands.sort(key=lambda x: (-x[0], x[1]))
            spent = 0
            for _score, mint, stake_sol, lane in cands:
                if slots_free <= 0 or len(orders) >= 14:
                    break
                coin = self.coins[mint]
                cap = int(coin.rq * SOL * 0.01 * 0.98)
                stake = min(int(stake_sol * SOL), cap)
                if stake < 12_000_000:
                    continue
                if cash - spent < stake + 2 * TX_FEE:
                    continue
                orders.append(self._order("buy", mint, stake, SLIP_BUY_BPS))
                prev = self.pending_buy.get(mint)
                self.pending_buy[mint] = {
                    "attempts": prev["attempts"] if prev else 0,
                    "lane": lane,
                    "retry": False,
                }
                spent += stake + TX_FEE
                slots_free -= 1
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "batch":
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
