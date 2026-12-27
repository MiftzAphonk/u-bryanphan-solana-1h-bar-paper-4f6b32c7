"""Solana 1H Bar Paper Sprint entry.

hello / batch / orders / bar strategy (agent-fun/bars-replay/v1):

A diversified cross-sectional momentum + trend ensemble over the seven
hourly-bar symbols, designed for a short (72-bar) future window where the
entry must beat an equal-weight buy-and-hold baseline after fees, slippage
and pool impact, with >= 8 trades and max drawdown <= 25%.

Design, in order of importance for that objective:

1. Beta core so an up window is not missed: SOL / JITOSOL / WETH carry a
   standing floor weight whenever the market regime is not clearly down.
   The book starts invested on the first tradable bar (no warm-up history
   is assumed) with a tilted, diversified allocation, then the signal
   ensemble takes over as bars accumulate.
2. Cross-sectional momentum sleeve: each symbol is scored on vol-normalised
   4h / 12h / 24h returns plus an EMA(6) vs EMA(18) trend term. Only
   positive-score symbols are bought, sized inverse-volatility, capped at
   the 25% per-symbol weight limit, concentrated in the leaders so an up
   window can beat the equal-weight baseline.
3. Regime-scaled gross exposure: breadth (share of symbols in an uptrend)
   and the median 12h return set total exposure from ~25% (broad downtrend,
   defensive names only) to ~98% (broad uptrend). Cutting losers and going
   to cash in a down window is how buy-and-hold is beaten there.
4. Trailing-stop / trend exits: a held symbol that falls materially from
   its peak close since entry while its momentum score is negative is
   exited in full and put on cooldown, rather than ridden down.
5. Drawdown brake: as equity drawdown from its peak grows past ~6% / 10% /
   15%, gross exposure is scaled down progressively, protecting the 25%
   guardrail and freeing cash to re-risk when the regime turns.
6. Churn control: fees (10 bps) + slippage (5 bps) + pool impact punish
   flipping, so rebalancing only happens when a target weight differs from
   the current weight by a material band, with a per-symbol cooldown
   between non-exit trades. Sells never fund buys in the same reply, so a
   small cash buffer is kept and rotations complete on the next bar.

Deterministic: no clock, no environment, no randomness; symbols are always
processed in sorted order. Warm-up batches only build history. Missing
bars simply leave a symbol's history unchanged and it is not traded on a
stale signal beyond holding what is already owned.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables (robust, round numbers; not fitted to the dev window) --------
MAX_WEIGHT = 0.24            # stay just under the 25% cap (price drift room)
REBALANCE_BAND = 0.10        # min |target - current| weight to trade
EXIT_BAND = 0.02             # exit a zero-target holding above this weight
MIN_TRADE_FRAC = 0.015       # min trade size as a fraction of equity
COOLDOWN_BARS = 3            # bars between non-exit trades in one symbol
STOP_COOLDOWN_BARS = 10      # bars a stopped-out symbol stays unbuyable
REBALANCE_EVERY = 4          # scheduled rebalances; exits may fire any bar
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 300
CORE_FLOOR = {"SOL": 0.08, "JITOSOL": 0.03, "WETH": 0.05}
INITIAL = {                  # first tradable bar, before any history exists
    "SOL": 0.20, "JITOSOL": 0.12, "WETH": 0.14, "RAY": 0.14,
    "WIF": 0.14, "POPCAT": 0.13, "FARTCOIN": 0.13,
}
# Higher-beta names get a prior in the momentum sleeve: in a broad up
# window they are what lets a long-only book outrun equal-weight holding.
BETA_PRIOR = {"FARTCOIN": 2.4, "POPCAT": 2.4, "WIF": 2.4, "RAY": 1.3,
              "SOL": 1.0, "JITOSOL": 0.7, "WETH": 0.6}

_history = {}        # symbol -> [close, ...] as floats (ratios only)
_peak_close = {}     # symbol -> peak close since the position was opened
_last_trade_seq = {} # symbol -> seq of last non-exit order
_stop_until = {}     # symbol -> seq before which it may not be re-bought
_equity_peak = 0


def _ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def _ret(values, hours):
    if len(values) <= hours or values[-1 - hours] <= 0:
        return None
    return values[-1] / values[-1 - hours] - 1.0


def _vol(values):
    """Hourly log-return stdev over the last 24 bars, floored/capped."""
    rets = []
    for a, b in zip(values[-25:-1], values[-24:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 3:
        return 0.008  # typical hourly crypto vol prior
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return min(0.04, max(0.002, math.sqrt(var)))


def _score(values):
    """Vol-normalised multi-horizon momentum + trend score (t-stat-like)."""
    vol = _vol(values)
    total, weight = 0.0, 0.0
    for hours, w in ((6, 0.25), (12, 0.40), (24, 0.35)):
        r = _ret(values, hours)
        if r is not None:
            total += w * r / (vol * math.sqrt(hours))
            weight += w
    if weight == 0:
        return 0.0, vol
    score = total / weight
    fast, slow = _ema(values[-36:], 6), _ema(values[-36:], 18)
    if fast and slow:
        score += 0.4 * (fast / slow - 1.0) / max(vol, 0.004)
        # keep the trend term from dominating on a tiny-vol symbol
        score = max(-6.0, min(6.0, score))
    return score, vol


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return 0.0
    return xs[n // 2] if n % 2 else 0.5 * (xs[n // 2 - 1] + xs[n // 2])


def _targets(state, symbols):
    """Target weights {symbol: weight} for this bar."""
    scores, vols = {}, {}
    for s in symbols:
        hist = _history.get(s, [])
        if len(hist) >= 3:
            scores[s], vols[s] = _score(hist)
    if len(scores) < 3:
        return dict(INITIAL)

    # --- regime: breadth + median medium-term return -----------------------
    breadth = 0
    med_rets = []
    for s in scores:
        hist = _history[s]
        fast, slow = _ema(hist[-36:], 6), _ema(hist[-36:], 18)
        if fast and slow and fast > slow:
            breadth += 1
        r = _ret(hist, 12) or _ret(hist, 6) or _ret(hist, 4)
        if r is not None:
            med_rets.append(r)
    breadth_frac = breadth / len(scores)
    med = _median(med_rets)

    if breadth_frac >= 0.7 and med > 0:
        gross = 0.98
    elif breadth_frac >= 0.55:
        gross = 0.97
    elif breadth_frac >= 0.4:
        gross = 0.95
    elif breadth_frac >= 0.28:
        gross = 0.80
    else:
        gross = 0.50
    if med < -0.05:
        gross = min(gross, 0.45)
    elif med < -0.025:
        gross = min(gross, 0.70)
    elif med > 0.03:
        gross = max(gross, 0.95)

    # --- drawdown brake -----------------------------------------------------
    if _equity_peak > 0 and state.equity > 0:
        dd = 1.0 - state.equity / _equity_peak
        if dd > 0.18:
            gross *= 0.40
        elif dd > 0.12:
            gross *= 0.60
        elif dd > 0.08:
            gross *= 0.80

    # --- beta core floor, scaled by regime ---------------------------------
    core_scale = 1.0 if gross >= 0.7 else (0.6 if gross >= 0.45 else 0.3)
    targets = {}
    for s, floor in CORE_FLOOR.items():
        if s in scores and scores[s] > -2.5:
            targets[s] = floor * core_scale

    # --- momentum sleeve over the remaining gross --------------------------
    sleeve = max(0.0, gross - sum(targets.values()))
    # Incumbency hysteresis: a held name needs a clearly better challenger
    # to displace it, which keeps rotation (and its costs) down.
    adj = {s: scores[s] + (0.5 if s in state.positions else 0.0) for s in scores}
    ranked = sorted(scores, key=lambda s: (-adj[s], s))
    def _trend_ok(s):
        hist = _history[s]
        r24 = _ret(hist, 24)
        ema18 = _ema(hist[-36:], 18)
        # No sleeve buys into a clear downtrend (falling-knife relief
        # rallies whipsaw); a very strong score may override as a reversal.
        if adj[s] > 1.4:
            return True
        if r24 is not None and r24 < -0.02:
            return False
        return ema18 is None or hist[-1] >= ema18 * 0.995
    leaders = [s for s in ranked
               if adj[s] > 0.4 and _trend_ok(s)
               and state.seq >= _stop_until.get(s, -1)][:5]
    if leaders and sleeve > 0:
        raw = {}
        for s in leaders:
            strength = min(max(adj[s], 0.05), 4.0) ** 1.5
            raw[s] = strength * BETA_PRIOR.get(s, 1.0) / (vols[s] * 100.0) ** 0.25
        total_raw = sum(raw.values())
        for s in leaders:
            targets[s] = targets.get(s, 0.0) + sleeve * raw[s] / total_raw
    elif gross >= 0.7:
        # Broadly up but no clear leader: spread over the core instead of
        # sitting in cash and losing to buy-and-hold by default.
        for s in CORE_FLOOR:
            if s in scores:
                targets[s] = targets.get(s, 0.0) + sleeve / len(CORE_FLOOR)

    # --- trailing-stop / trend exits ---------------------------------------
    for s in list(targets):
        hist = _history.get(s, [])
        held = s in state.positions
        if held and hist and s in _peak_close and _peak_close[s] > 0:
            stop = max(0.07, 4.0 * vols.get(s, 0.008))
            if hist[-1] < _peak_close[s] * (1.0 - stop) and scores.get(s, 0.0) < -0.3:
                targets[s] = 0.0
                _stop_until[s] = state.seq + STOP_COOLDOWN_BARS
                _peak_close.pop(s, None)

    # --- cap, then renormalise only downward (never lever the cap away) ----
    targets = {s: min(w, MAX_WEIGHT) for s, w in targets.items() if w > 0.005}
    # If caps left the book well under its gross target in an up regime,
    # top up the ranked names that still have room rather than sit in cash.
    if gross >= 0.8:
        for s in ranked:
            short = gross - sum(targets.values())
            if short <= 0.01:
                break
            if adj[s] > -0.5 and state.seq >= _stop_until.get(s, -1):
                targets[s] = min(MAX_WEIGHT, targets.get(s, 0.0) + short)
    total = sum(targets.values())
    if total > 0.99:
        targets = {s: w * 0.99 / total for s, w in targets.items()}
    return targets


def on_batch(state, batch):
    global _equity_peak
    # Build history from every bar in this batch (warm-up included).
    fresh = set()
    for bar in batch.get("bars", []):
        sym = bar.get("symbol")
        close = bar.get("c")
        if sym and close is not None:
            price = float(int(close))
            if price > 0:
                _history.setdefault(sym, []).append(price)
                fresh.add(sym)
    if state.equity > _equity_peak:
        _equity_peak = state.equity
    # Track peak close while a position is held; reset when flat.
    for sym in list(_peak_close):
        if sym not in state.positions:
            del _peak_close[sym]
    for sym in state.positions:
        hist = _history.get(sym, [])
        if hist:
            _peak_close[sym] = max(_peak_close.get(sym, hist[-1]), hist[-1])

    if state.warming_up or state.equity <= 0:
        return []

    symbols = sorted(state.symbols)
    targets = _targets(state, symbols)
    equity = float(state.equity)
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    min_trade = max(min_notional, int(MIN_TRADE_FRAC * equity))
    max_orders = int(state.hello["caps"]["max_orders_per_bar"])

    current = {}
    for sym in symbols:
        held = state.positions.get(sym)
        current[sym] = (state.value(sym, held.qty) / equity) if held else 0.0

    orders = []
    # Scheduled rebalances every REBALANCE_EVERY bars; the buy window spans
    # the scheduled bar and the next one, because sell proceeds only arrive
    # after the next open and cannot fund same-reply buys. Full exits
    # (trailing stop / zero target) may fire on any bar.
    scheduled = state.seq % REBALANCE_EVERY == 0
    buy_window = state.seq % REBALANCE_EVERY in (0, 1)

    # Sells first: exits and trims. (Proceeds cannot fund same-reply buys,
    # so rotations complete next bar from the freed cash.)
    for sym in symbols:
        held = state.positions.get(sym)
        if not held or held.qty <= 0 or sym not in fresh:
            continue
        target = targets.get(sym, 0.0)
        diff = current[sym] - target
        is_exit = target <= 0.005
        if is_exit and current[sym] < EXIT_BAND:
            continue
        if not is_exit and (diff < REBALANCE_BAND or not scheduled):
            continue
        if not is_exit and state.seq - _last_trade_seq.get(sym, -99) < COOLDOWN_BARS:
            continue
        value = state.value(sym, held.qty)
        if value <= 0:
            continue
        sell_value = value if is_exit else int(diff * equity)
        if sell_value < min_trade and not is_exit:
            continue
        qty = held.qty if is_exit else min(held.qty, held.qty * sell_value // value)
        if qty <= 0:
            continue
        if not is_exit and value - sell_value < min_trade:
            qty = held.qty  # avoid leaving dust behind
        orders.append({"side": "sell", "symbol": sym, "qty": qty,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        if not is_exit:
            _last_trade_seq[sym] = state.seq

    # Buys with the cash actually on hand, largest shortfall first.
    cash = int(state.cash)
    if not buy_window:
        return orders[:max_orders]
    shortfalls = []
    for sym in symbols:
        if sym not in fresh or state.close(sym) is None:
            continue
        if state.seq < _stop_until.get(sym, -1):
            continue
        diff = targets.get(sym, 0.0) - current[sym]
        if diff >= REBALANCE_BAND or (current[sym] == 0 and targets.get(sym, 0.0) >= 0.06):
            if state.seq - _last_trade_seq.get(sym, -99) >= COOLDOWN_BARS or current[sym] == 0:
                shortfalls.append((-diff, sym))
    for _, sym in sorted(shortfalls):
        if len(orders) >= max_orders or cash < min_trade:
            break
        want = int((targets[sym] - current[sym]) * equity)
        spend = min(want, cash, int(state.weight_room(sym)))
        if spend < min_trade:
            continue
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": spend,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        cash -= spend
        _last_trade_seq[sym] = state.seq

    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
