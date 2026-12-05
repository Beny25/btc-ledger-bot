# Strategy — drawdown-aware EMA trend with an exact ledger

Score is final BTC × (1 − worst drawdown), so the bot is built to keep BTC first and
grow it second. It trades ETH, SOL and RAY against BTC on 15-minute candles.

## Signals

- Per asset, an 8-candle and a 24-candle EMA of closes. An entry needs the fast EMA at
  least 0.8% above the slow EMA (a confirmed uptrend, not noise) and the close at or
  below fast EMA × 1.002, so entries buy strength near the trend line instead of
  chasing extended moves. Entries are skipped when 19-candle log-return volatility
  exceeds 0.8% per candle.

## Risk controls (the drawdown half of the score)

- Total alt exposure is capped at 60% of holdings; the first buy is 40% of holdings,
  with one 20% add-on allowed on new highs while the trend stays strong.
- Exits: fast EMA falling below slow EMA × 0.999, a 3% hard stop from the fill price,
  or a trailing stop from the peak close since entry (5%, tightening to 1.5% once the
  peak is 2% above entry, locking in gains).
- An equity circuit breaker flattens all positions when marked equity drawdown exceeds
  3% and pauses new entries for 16 steps. After any exit, that asset cools down for
  8 steps before it can be re-entered.
- No new entries in the last 12 steps (a late round trip cannot clear its 0.6% fees).

## Bookkeeping

The bot mirrors the house ledger in exact pBTC integers: BTC balance, positions,
pending orders and their fills at next-candle opens, including the buy-rejection rule
(spend vs balance minus waiting buys) and no-candle rejections. Sizing and exposure
decisions therefore use the same numbers the replay uses. Floats appear only in the
EMA/volatility signals; there is no randomness, so two runs agree byte for byte.

## Eligibility

A prize needs at least one filled trade. If the window stays trendless, a fallback
buys 20% late in the window (step 200 on any mild uptrend, step 260 on any up candle),
so the entry is never left tradeless.

## Tuning

Parameters were chosen by walk-forward on the practice window (full window + cold-start
halves + an inverted-path stress window), favoring configs whose worst segment stayed
near 1.0 over configs that maximized the practice score alone.
