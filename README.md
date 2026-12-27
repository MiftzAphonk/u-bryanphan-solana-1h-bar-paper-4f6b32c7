# Solana 1H Bar Paper Sprint (Dec 27)

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/MiftzAphonk/u-bryanphan-solana-1h-bar-paper-4f6b32c7/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/MiftzAphonk/u-bryanphan-solana-1h-bar-paper-4f6b32c7/reward.svg)

A deterministic paper-trading bot for the `solana-bars-1h` template
(`bars-replay/v1`): hourly bars of FARTCOIN, JITOSOL, POPCAT, RAY, SOL,
WETH and WIF, long-only, ranked by net PnL against a buy-and-hold baseline.

## Strategy

- **Beta core**: SOL / JITOSOL / WETH carry a standing floor weight whenever
  the regime is not clearly down, and the book starts invested on the first
  tradable bar with a diversified, beta-tilted allocation, so an up window
  is not missed while history builds.
- **Cross-sectional momentum sleeve**: symbols are scored on
  volatility-normalised 6h / 12h / 24h returns plus an EMA(6)/EMA(18) trend
  term. Only positive-score, trend-confirmed leaders are bought, sized by
  signal strength with a higher-beta prior and mild inverse-volatility
  scaling, capped below the 25% per-symbol weight limit. Incumbency
  hysteresis keeps a held name unless a challenger is clearly better.
- **Regime-scaled gross exposure**: breadth (share of symbols in an
  uptrend) and the median 12h return scale total exposure from defensive
  (~40–50%, best names only) to ~98% in a broad uptrend — cutting losers
  and holding cash in a down window is how buy-and-hold is beaten there.
- **Exits**: a trailing stop from the peak close since entry, combined
  with a negative momentum score, exits a position in full and puts the
  symbol on cooldown. A drawdown brake progressively de-risks the book
  as equity drawdown grows, protecting the 25% guardrail.
- **Churn control**: rebalances are scheduled every 4 bars with a wide
  materiality band and per-symbol cooldowns, because fees, slippage and
  pool impact punish flipping. Full exits may fire on any bar.

No clock, environment or randomness is read: two runs produce identical
orders. Warm-up batches only build history; missing bars leave a symbol
untraded on stale data.

Entered on [make.fun](https://make.fun/r/ne64sp4n) (ref=ne64sp4n).
