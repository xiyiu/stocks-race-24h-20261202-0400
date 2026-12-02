"""Equal-weight buy-and-hold with frequent small rebalancing + regime guards.

Strategy (built from the paper-trading systems' lessons, adapted to 1-minute
tokenized-stock bars where a full round trip costs ~42 bps and 1-minute moves
average only 0.4-5.1 bps):
- Core: equal-weight long-only portfolio over the 4 tokenized stocks, $250 each
  at the start. On the dev window every active-trading variant lost money to
  fees (house EMA-cross -6.5%, house momentum -3.6%, our own swing/SnR/dip
  variants -$2.42 to -$19.09); buy-and-hold made +$1.96.
- Rebalance every 20 bars to equal weight with a 0.15% band. The drift amounts
  are tiny, so the extra trades cost almost nothing (~$0.04 extra fees for
  +25 trades on dev), but they clear the race guardrail of >= 20 trades.
- Broad regime exit (27's regime module + 29's cooldown + WLFI journal
  lesson: never chase, never reopen immediately after a stop): if all 4
  assets' 120-bar returns are below -0.5% or equity drawdown from peak
  exceeds 3%, sell everything to cash. Re-enter only after a 60-bar cooldown
  AND at least 2 assets' 120-bar returns back above +0.2%.
- Per-asset circuit breaker: if one asset's 60-bar return falls below -1.5%,
  sell that position and ban rebuys of it for 60 bars, so a single-stock
  crash (TSLA/NVDA can drop 5% in an hour) cannot be averaged into by the
  rebalancer. Costs $0.09 on the dev window; caps a single-stock crash leg
  at ~1.5% of that position.
- Risk caps (09/quant-2.0 lessons): long only, no leverage, at most 25% of
  equity per asset (well under the 50% cap), no order under $1, cash never
  below 0 (buys in one reply capped by cash on hand; sells never fund buys
  of the same reply).
- Deterministic: pure function of the bars and hello.seed; no clock, no
  randomness, no environment reads, so two runs produce byte-identical
  action logs.

hello, batch, orders, bar: the bot speaks agent-fun/bars-replay/v1 via the
vendored shim (vendor/makefun_bars.py, byte-identical to the kit SDK).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
START_EACH = 250_000_000          # $250 per asset at the start, in quote units
REBALANCE_EVERY = 20              # bars between rebalance checks
BAND_BPS = 15                     # 0.15% band around the equal-weight target
MIN_NOTIONAL = 1_010_000          # $1.01, just above the $1 minimum
MAX_SLIPPAGE_BPS = 10_000         # wide open: 1-minute opens never move 100%
LOOKBACK = 120                    # bars for the regime read
EXIT_RET_BPS = -50                # -0.5%: all assets below this -> exit
EXIT_DD_BPS = 300                 # 3% equity drawdown from peak -> exit
REENTER_RET_BPS = 20              # +0.2%: 2+ assets above this -> re-enter
REENTER_COOLDOWN = 60             # bars to wait after an exit before re-entering
BREAKER_RET_BPS = -150            # -1.5% in 60 bars: single-asset circuit breaker
BREAKER_BAN = 60                  # bars a broken asset stays unbought

_history = {s: [] for s in SYMBOLS}
_out = False
_cool = 0
_peak = 1_000_000_000
_ban = {s: 0 for s in SYMBOLS}


def _ret_bps(hist, n):
    """Trailing n-bar return in bps, or None without enough bars."""
    if len(hist) < n + 1:
        return None
    return (hist[-1] - hist[-n - 1]) * 10_000 // hist[-n - 1]


def _qty_for_value(state, symbol, value_quote_units):
    """Raw token qty worth value_quote_units at the latest close."""
    price = state.close(symbol)
    if price is None or price <= 0:
        return 0
    return value_quote_units * 10**9 // price


def on_batch(state, batch):
    global _out, _cool, _peak
    if state.warming_up:
        return []
    for s in SYMBOLS:
        c = state.close(s)
        if c is not None:
            _history[s].append(c)
    equity = state.equity
    if equity > _peak:
        _peak = equity
    for s in SYMBOLS:
        if _ban[s] > 0:
            _ban[s] -= 1

    # --- broad regime exit / re-entry (27 regime module, 29 cooldown, WLFI) ---
    if len(_history[SYMBOLS[0]]) >= LOOKBACK + 1:
        rets = {s: _ret_bps(_history[s], LOOKBACK) for s in SYMBOLS}
        if not _out:
            dd_bps = (_peak - equity) * 10_000 // _peak if _peak > 0 else 0
            if all(r is not None and r < EXIT_RET_BPS for r in rets.values()) or dd_bps > EXIT_DD_BPS:
                orders = []
                for s in SYMBOLS:
                    h = state.positions.get(s)
                    if h is not None and h.qty > 0:
                        orders.append({"side": "sell", "symbol": s, "qty": h.qty,
                                       "max_slippage_bps": MAX_SLIPPAGE_BPS})
                _out = True
                _cool = REENTER_COOLDOWN
                return orders
        else:
            if _cool > 0:
                _cool -= 1
                return []
            if sum(1 for r in rets.values() if r is not None and r > REENTER_RET_BPS) >= 2:
                _out = False
                cash = state.cash
                per = min(START_EACH, cash // 4)
                if per < MIN_NOTIONAL:
                    return []
                return [{"side": "buy", "symbol": s, "notional_quote_units": per,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS} for s in SYMBOLS]
            return []

    # --- per-asset circuit breaker: never average into a crashing stock ---
    if len(_history[SYMBOLS[0]]) >= 61:
        orders = []
        for s in SYMBOLS:
            r60 = _ret_bps(_history[s], 60)
            h = state.positions.get(s)
            if h is not None and h.qty > 0 and r60 is not None and r60 < BREAKER_RET_BPS:
                orders.append({"side": "sell", "symbol": s, "qty": h.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                _ban[s] = BREAKER_BAN
        if orders:
            return orders

    # --- start: equal-weight entry ---
    if state.seq == 0:
        return [{"side": "buy", "symbol": s, "notional_quote_units": START_EACH,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS} for s in SYMBOLS]

    # --- rebalance to equal weight every REBALANCE_EVERY bars ---
    if state.seq % REBALANCE_EVERY != 0:
        return []
    target = equity // 4
    orders = []
    cash = state.cash
    for s in SYMBOLS:
        if _ban[s] > 0:
            continue
        h = state.positions.get(s)
        held_qty = h.qty if h is not None else 0
        val = state.value(s, held_qty) if held_qty > 0 else 0
        hi = target * (10_000 + BAND_BPS) // 10_000
        lo = target * (10_000 - BAND_BPS) // 10_000
        if val > hi:
            qty = _qty_for_value(state, s, val - target)
            if qty > 0 and state.value(s, qty) >= MIN_NOTIONAL:
                orders.append({"side": "sell", "symbol": s, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
        elif val < lo:
            need = target - val
            room = state.weight_room(s)
            spend = min(need, room, cash)
            if spend >= MIN_NOTIONAL:
                orders.append({"side": "buy", "symbol": s, "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend
    return orders


makefun_bars.run(on_batch)
