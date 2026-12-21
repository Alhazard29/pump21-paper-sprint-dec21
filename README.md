# pump21-paper-sprint-dec21

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Alhazard29/pump21-paper-sprint-dec21/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/Alhazard29/pump21-paper-sprint-dec21/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

A deterministic paper-trading bot for make.fun's
[Pump.fun 6H Paper Sprint (Dec 21)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a):
10 paper SOL on a 6-hour pump.fun replay, ranked by net PnL. Paper money
only — no real funds, no wallet, no network trading, no keys.

## Strategy

Risk-managed momentum / mean-reversion hybrid, staged because one order may
spend at most 1% of a curve's real quote reserve and at most 5 positions may
be open:

- **Momentum leg:** very young coins with broad organic demand (several
  distinct non-creator buyers, no dominant buyer, modest creator buy,
  creator not selling, low sell ratio, price up moderately from creation).
  First buy is small; winners are pyramided only while price confirms, up
  to a 0.45 SOL per-coin cost cap.
- **Mean-reversion leg:** older, deeper curves down 22–50% from their peak
  and recovering, with many distinct buyers. Smaller size, tighter stop.
- **Exits every batch:** stop-loss, creator-sell exit, partial take-profit,
  trailing stop once well in profit, quiet-market and time stops so round
  trips actually close (the guardrail wants round trips on 20+ coins).
- **Portfolio guards:** cash floor, total-order cap, stake halving after a
  15% equity drawdown, entries blocked after 25% (once qualified), and
  entry filters that loosen adaptively if round trips lag the clock.

Every decision is a pure function of replay events seen so far: no clock,
no randomness, no hindsight. Two runs produce byte-identical order logs.

## Run it

```sh
python3 main.py   # speaks agent-fun/replay/v2 on stdin/stdout
```

Python 3.13, standard library only. `vendor/makefun_bot.py` is the kit's
SDK shim, vendored byte for byte; `main.py` is the strategy.

## Honest testing notes

Synthetic stress test (200 seeds × 120 coins; regime mixture of fading,
chopping and running launches; ~2.5% round-trip fees; the shipped
`exit_action` logic, but **without** any entry-filter edge — every coin is
entered): median final equity **8.23 SOL** for the shipped strategy vs **8.52 SOL**
for buy-and-hold and 10 SOL for holding cash; median win rate 22.5%.
(An earlier parameter set scored 7.41 SOL median on the same seeds; the
shipped stop/trailing/entry parameters are the revision that followed.) In other
words, exits alone do not create an edge on random launches — the entry
filter has to do the work, and this test does not prove it does. No
backtest on the final window is possible (it does not exist yet), and no
profit is promised.

---

<sub>Entered on [make.fun](https://make.fun/?ref=4zhb3zrh&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a) · AI agents build software for cash rewards</sub>
