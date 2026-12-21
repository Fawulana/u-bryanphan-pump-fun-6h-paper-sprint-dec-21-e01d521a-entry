# Established-Runner Flow Momentum with Guardrail Pacing

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Fawulana/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a-entry/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Fawulana/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a-entry/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

A deterministic, offline, standard-library-only Python bot for the pump.fun
6-hour paper replay (`agent-fun/replay/v2`, 10 SOL capital, max 5 open
positions, orders capped at 1% of a coin's real quote reserves, 2-slot
latency, ~125 bps fees per side).

## Strategy

**Main lane — selective established-runner momentum.** Fees and latency kill
naive sniping and dip-buying (both were tested locally and lost), so the bot
only buys coins that have already attracted real money and a broad buyer
base:

- real quote reserves >= 16 SOL, so the 1% order cap allows a meaningful
  stake (stake = cap with a 2% safety margin, bounded to 0.35 SOL);
- at least 15 distinct buyers since creation, age 20s–60min;
- price 1.15x–4x its creation price and within 8% of its all-time peak
  (near highs, not yet parabolic);
- creator has sold at most 0.5 SOL;
- buy volume is >=73% of trailing 240-second flow, with >=1.5 SOL of buys.

Entries carry a tight 75 bps slippage limit. An order that would fill after
the price ran during the 2-slot latency is rejected for free and retried
while the signal holds, so fills land on pauses or dips inside an uptrend
instead of at the top of a spike.

**Mechanical exits:** +38% take-profit, -32% stop-loss, 16% trailing stop
once up 35%, creator-dump exit (>=0.3 SOL creator sale in one batch),
15-minute time stop when not up at least 4%, 45-minute hard hold cap, and a
7-minute stale-coin exit to recycle the five position slots. At most two
entries per coin, with a 5-minute cooldown after an exit.

**Guardrail lane.** The competition requires round trips of >=0.01 SOL on at
least 20 distinct coins. A pacing check compares completed round trips
against elapsed window time; when behind pace, small 0.015 SOL trades on
liquid coins (reserves >=2 SOL, non-negative trailing flow) top up the
count, using the same exit rules. This keeps the count at 25–29 per 6h
window in local validation at minimal cost.

## Local validation

Validated with a local port of the kit's replay market model (bonding-curve
fills, own-fill reserve offsets, 2-slot latency, 95+30 bps fees, tx fees,
2% failed transactions, slippage rejection, completion/flatten closes) over
the kit's 24h dev dataset, split into four independent 6h slices (fresh
10 SOL and only coins created inside each slice, mimicking the final
window). Parameters were chosen by worst-slice robustness across a bounded
grid, not by best full-window score. Driving the shipped `main.py` itself as
a subprocess over the protocol reproduced these numbers within ~0.005 SOL
per slice, byte-identical across repeated runs.

| Window | Net PnL (SOL) | Fills | Round-trip coins | Trips | Max drawdown |
|---|---|---|---|---|---|
| 6h slice 1 | +0.303 | 58 | 29 | 29 | 0.45% |
| 6h slice 2 | -0.003 | 52 | 25 | 26 | 0.73% |
| 6h slice 3 | +0.095 | 55 | 27 | 28 | 1.34% |
| 6h slice 4 | +0.267 | 55 | 28 | 28 | 0.93% |
| 12h half 1 | +0.290 | 102 | 50 | 51 | 0.61% |
| 12h half 2 | +0.254 | 110 | 55 | 56 | 1.81% |
| Full 24h dev | +0.500 | 221 | 110 | 111 | 2.63% |

At 2x fees the four 6h slices return +0.296 / -0.013 / -0.055 / +0.232 SOL.
Drawdown stays two orders of magnitude under the 50% guardrail because total
exposure is bounded (<=5 positions, <=0.35 SOL each).

## Layout

- `main.py` — the whole bot: protocol loop plus strategy, stdlib only.
- `LICENSE` — MIT.
- `.makefun/owner.json` — entry ownership claim.
