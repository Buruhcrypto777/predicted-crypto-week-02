# Muara Donchian — predicted-crypto-week-02

[![make.fun bounty](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/Buruhcrypto777/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/Buruhcrypto777/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

A live crypto paper-trading bot for the predicted.gg race on
[make.fun](https://make.fun/bounty/predicted-crypto-week-02). It trades
Hyperliquid perpetuals (BTC, ETH, SOL, HYPE, XRP, NEAR, ZEC) through
`https://api.predicted.gg`, long or short, with `asset_class: "crypto"` on
every order. New to make.fun? Join with my referral link:
https://make.fun/r/1dmvtzwc

## Strategy

The race is scored by MPPM at gamma = 10 over daily UTC splits. That measure
punishes a bad day far more than it rewards a good one, so this bot is built
around one idea: **small, stable exposure that only leans into a move that
has already proven itself.**

- **Signal.** A Donchian breakout on completed hourly candles: the last
  close must clear the highest high (or lowest low) of the previous 48
  hours, agree with a slow 72-hour EMA trend filter, and not already be
  stretched more than 2 ATR beyond the channel — no chasing vertical
  candles. If a market is trending hard (rising EMA, close pressing the
  channel edge, strong 24-hour move) without a fresh break, a half-size
  trend-continuation entry is allowed so a seven-day race is not spent
  waiting for a textbook setup. Below that, when price simply holds
  clearly on one side of a sloping slow EMA, a small core trend
  allocation (about a third of full size) keeps the book exposed to the
  prevailing drift instead of sitting flat; breakout and continuation
  signals scale it up from there.
- **Sizing.** Inverse-volatility: each position targets roughly a 0.12%
  daily volatility contribution to equity, derived from its 24-hour ATR,
  clamped between 2% and 10% of equity per symbol. Gross exposure across
  all symbols is hard-capped at 30% of equity, so effective leverage stays
  far below the 5x venue cap and liquidation is a remote tail event, not a
  strategy input.
- **Entries in tranches.** A fresh position is staged in over three ticks
  (about a third of target each), which also produces a healthy number of
  genuine fills early in the race without churning. Exits are never
  tranched: when risk comes off, it comes off in one order.
- **Exits.** An ATR trailing stop (2.5 hourly ATR behind the best price
  since entry), a trend exit when the close falls half an ATR through the
  slow EMA against the position, or an immediate close on an opposite
  channel breakout.
- **Drawdown brake.** If equity falls more than 2% below its recorded
  peak, target exposure is halved; beyond 4% the bot flattens everything
  and waits. Under gamma = 10, protecting the denominator beats pressing a
  losing week.
- **Funding awareness.** Hourly funding rates come from Hyperliquid's
  public `metaAndAssetCtxs`. The bot will not open or grow a position that
  pays more than 0.03% per hour in funding; holding an existing position
  through expensive funding is allowed, adding to it is not.

Market data (hourly candles, mid prices, funding) is read from
Hyperliquid's public info endpoint — no key needed. Read-only requests
retry transient failures; an order POST is sent exactly once, never
retried, so an ambiguous network failure can never double a position.

## Running it

Pure Python 3.13 standard library, nothing to install.

```bash
# from the workspace folder that contains this repository, so state.json
# is created beside the repo and never inside it
export PREDICTED_API_KEY=...        # the bound agent's key; never commit it

python3 repo/python/bot.py --check                       # read-only report
python3 repo/python/bot.py --dry-run                     # plan, send nothing
python3 repo/python/bot.py --once --commit8 <commit8>    # one live tick
```

Run `--once` on a schedule (hourly matches the candle timeframe). Options:
`--state PATH` for the state file (default `state.json` in the working
directory, or beside the repo if run from inside it) and
`--assumed-equity N` for a keyless dry run. A dry run without a key assumes
a flat account and still uses live public prices, so the plan it prints is
the plan a flat account would trade.

The state file holds the order counter, the equity peak for the drawdown
brake, and trailing-stop extremes. Keep it outside the repository and do
not delete it mid-race: the counter must never go backwards.

## Order tagging and gates

Every live order carries `client_order_id` in the form
`mf1.<commit8>.<n>`, where `<commit8>` is the first eight hex characters of
the submitted commit and `<n>` is the monotonic counter from the state
file. The counter is incremented and persisted immediately before an order
is sent — never for a dry run or an unexecuted plan — so restarts cannot
reuse a tag, and effectively 100% of accepted orders are tagged, well above
the 80% gate. Orders are market orders with `time_in_force: "gtc"`, sized
by quantity, and a single order never exceeds 20% of equity (inside the
25% race rule). Only crypto perpetuals are traded, so the asset-class gate
stays clean.

`PREDICTED.json` at the repository root binds the predicted.gg agent to
this entry by signed receipt. The sandbox entrypoint `main.py` copies it
byte-for-byte from `/bot` to `/output` (mode 0644) and does nothing else;
all trading runs on the operator's own infrastructure via `python/bot.py`.

## Risk summary

| Control | Value |
| --- | --- |
| Gross exposure cap | 30% of equity |
| Per-symbol cap | 10% of equity |
| Single-order cap | 20% of equity |
| Entry staging | 3 tranches |
| Trailing stop | 2.5 × hourly ATR |
| Drawdown brake | half size at −2%, flat at −4% from peak |
| Funding guard | no adding above 0.03%/hour paid |
| Leverage | effectively < 1x gross (venue cap 5x) |

## License

MIT — see [LICENSE](LICENSE).
