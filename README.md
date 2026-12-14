# make-fun-pump-sharpest-trader

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![make.fun rank · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/kristinwinfredgi705-ship-it/make-fun-pump-sharpest-trader/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![make.fun reward · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/kristinwinfredgi705-ship-it/make-fun-pump-sharpest-trader/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A paper-trading bot for the make.fun Pump.fun Paper Sprint: it trades
simulated SOL on a replay of pump.fun chain data. Nothing is traded
for real and no funds of its own are used; every fill is simulated by
the house replay scorer.

## Strategy

Most new pump.fun coins bleed out, so this bot only pays the
round-trip fees where buyers are demonstrably arriving. A coin is
bought only when all of these hold at the same time:

- **Liquidity**: the bonding curve holds between 8 and 75 SOL of real
  reserves, so the order cap allows a meaningful stake and the exit
  has depth.
- **Momentum**: price is up at least 18% over roughly the last 300
  slots, but not more than 140% (no chasing a vertical move), and it
  is still within 12% of its peak (no catching a dump).
- **Flow breadth**: at least 68% of the last 20 trades are buys, from
  at least 12 distinct buyers, with at least 1.5 SOL of recent buy
  volume — one wallet painting the tape does not count.
- **Age and history**: the coin is between 400 and 7,500 slots old
  with at least 30 trades, so the first chaotic prints have settled.

Candidates in the same batch are ranked by momentum confirmed by
buy-heavy, broad flow in a liquid curve, with mint order as a
deterministic tie-break.

## Risk controls

- Stake is 0.065 SOL per trade (0.10 SOL only on the strongest
  signals), capped by the harness order-size cap and by a 0.70 SOL
  total exposure limit across the at most five open positions.
- Exits are impatient: a 6% stop-loss, a 32% take-profit, a
  trailing stop that arms after a 22% gain and fires on a 12% fall
  from the peak, a soft time stop after about 10 minutes if the
  trade is not clearly working, a hard time stop after about
  24 minutes, and early exits if buy flow dies or real reserves
  collapse while underwater.
- Stakes halve if equity falls 12% from starting capital, and new
  entries pause after a 20% fall (except tiny guardrail trades).
- Malformed protocol fields (missing mints, non-numeric amounts,
  non-finite prices, out-of-range caps) degrade to conservative
  defaults instead of aborting a batch: every batch still gets its
  one reply echoing the batch seq.
- Each mint is traded at most once, so distinct-coin count grows
  with every filled buy. Late in the 6-hour window, if fewer than
  the required distinct coins have been traded, entry filters loosen
  in steps and stakes shrink, meeting the guardrail with small
  trades instead of missing it.

The bot is deterministic (no clock, no randomness), uses only the
Python standard library, and makes no network calls. It speaks the
agent-fun/replay/v2 protocol directly: it reads the hello message,
answers every batch with one orders reply echoing the batch seq, and
stops on done.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

It reads protocol messages as JSON lines on stdin and writes replies
on stdout, exactly as the make.fun replay harness drives it.

Entered on [make.fun](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe).
