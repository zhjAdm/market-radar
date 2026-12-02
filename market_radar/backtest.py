"""Lightweight backtests for strategy templates on cached daily bars.

Two views are produced:
1. Signal study: forward returns N bars after each signal vs the unconditional baseline.
2. Long-only pair test (templates with both buy and sell signals): enter at the close
   of a buy signal, exit at the close of a sell signal, with a flat per-side fee.

Deliberately simple: no slippage model, no position sizing, no shorting.
"""

from statistics import median

from .strategies import TEMPLATES, compute_events

DEFAULT_HORIZONS = (5, 20, 60)
TRADING_DAYS = 252


def _pct(a: float, b: float) -> float:
    return (b / a - 1.0) * 100.0 if a else 0.0


def _max_drawdown(equity: list[float]) -> float:
    peak, mdd = 0.0, 0.0
    for v in equity:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, (v / peak - 1.0) * 100.0)
    return mdd


def _cagr(total_ret_pct: float, bars: int) -> float | None:
    years = bars / TRADING_DAYS
    if years < 0.25:
        return None
    growth = 1 + total_ret_pct / 100.0
    if growth <= 0:
        return -100.0
    return (growth ** (1 / years) - 1) * 100.0


def _r(v, nd=2):
    return round(v, nd) if v is not None else None


def _horizon_stats(returns: list[float], side: str) -> dict:
    if not returns:
        return {"count": 0, "avg": None, "median": None, "win_rate": None}
    if side == "sell":
        wins = sum(1 for r in returns if r < 0)
    else:
        wins = sum(1 for r in returns if r > 0)
    return {
        "count": len(returns),
        "avg": _r(sum(returns) / len(returns)),
        "median": _r(median(returns)),
        "win_rate": _r(wins / len(returns) * 100.0, 1),
    }


def run_backtest(
    template_key: str,
    bars: list,
    params: dict,
    *,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    fee_pct: float = 0.05,
) -> dict:
    tpl = TEMPLATES[template_key]
    n = len(bars)
    if n < 60:
        raise ValueError(f"历史数据不足（{n} 根日线），至少需要 60 根")
    closes = [b.close for b in bars]
    events = compute_events(template_key, bars, params, 0)

    baseline = {}
    for h in horizons:
        rets = [_pct(closes[i], closes[i + h]) for i in range(n - h)]
        baseline[str(h)] = {
            "avg": _r(sum(rets) / len(rets)) if rets else None,
            "up_rate": _r(sum(1 for r in rets if r > 0) / len(rets) * 100.0, 1) if rets else None,
        }

    signals_out = []
    for sig in tpl.signals:
        series = events.get(sig.key) or [False] * n
        idxs = [i for i, v in enumerate(series) if v]
        per_h: dict[str, list[float]] = {str(h): [] for h in horizons}
        occurrences = []
        for i in idxs:
            fwd = {}
            for h in horizons:
                if i + h < n:
                    r = _pct(closes[i], closes[i + h])
                    per_h[str(h)].append(r)
                    fwd[str(h)] = _r(r)
                else:
                    fwd[str(h)] = None
            window = bars[i + 1:i + 21]
            if window:
                if sig.side == "sell":
                    adverse = _pct(closes[i], max(b.high for b in window))
                else:
                    adverse = _pct(closes[i], min(b.low for b in window))
            else:
                adverse = None
            occurrences.append(
                {"date": bars[i].date, "close": closes[i], "fwd": fwd, "adverse_20": _r(adverse)}
            )
        signals_out.append(
            {
                "key": sig.key,
                "label": sig.label,
                "side": sig.side,
                "count": len(idxs),
                "stats": {h: _horizon_stats(v, sig.side) for h, v in per_h.items()},
                "recent": list(reversed(occurrences[-15:])),
            }
        )

    result = {
        "template": template_key,
        "template_name": tpl.name,
        "params": params,
        "start": bars[0].date,
        "end": bars[-1].date,
        "bars": n,
        "horizons": list(horizons),
        "baseline": baseline,
        "signals": signals_out,
        "pair": None,
    }

    buy_keys = [s.key for s in tpl.signals if s.side == "buy"]
    sell_keys = [s.key for s in tpl.signals if s.side == "sell"]
    if buy_keys and sell_keys:
        result["pair"] = _pair_test(bars, events, buy_keys, sell_keys, fee_pct)
    return result


def _pair_test(bars, events, buy_keys, sell_keys, fee_pct: float) -> dict:
    n = len(bars)
    closes = [b.close for b in bars]
    fee = fee_pct / 100.0
    buy = [any(events[k][i] for k in buy_keys) for i in range(n)]
    sell = [any(events[k][i] for k in sell_keys) for i in range(n)]

    cash, units = 1.0, 0.0
    entry_price, entry_date, entry_value = 0.0, "", 0.0
    equity: list[float] = []
    trades = []
    in_market_bars = 0
    for i in range(n):
        c = closes[i]
        if units == 0 and buy[i]:
            entry_value = cash
            units = cash * (1 - fee) / c
            cash = 0.0
            entry_price, entry_date = c, bars[i].date
        elif units > 0 and sell[i]:
            cash = units * c * (1 - fee)
            trades.append(
                {
                    "entry_date": entry_date,
                    "entry": entry_price,
                    "exit_date": bars[i].date,
                    "exit": c,
                    "ret": _r(_pct(entry_value, cash)),
                    "open": False,
                }
            )
            units = 0.0
        if units > 0:
            in_market_bars += 1
        equity.append(cash + units * c)

    if units > 0:
        trades.append(
            {
                "entry_date": entry_date,
                "entry": entry_price,
                "exit_date": bars[-1].date,
                "exit": closes[-1],
                "ret": _r(_pct(entry_value, units * closes[-1])),
                "open": True,
            }
        )

    total = (equity[-1] - 1.0) * 100.0
    bh_equity = [c / closes[0] for c in closes]
    bh_total = (bh_equity[-1] - 1.0) * 100.0
    closed = [t for t in trades if not t["open"]]
    wins = sum(1 for t in closed if t["ret"] > 0)
    return {
        "trades": len(trades),
        "closed_trades": len(closed),
        "win_rate": _r(wins / len(closed) * 100.0, 1) if closed else None,
        "avg_trade": _r(sum(t["ret"] for t in closed) / len(closed)) if closed else None,
        "total_return": _r(total),
        "cagr": _r(_cagr(total, n)),
        "max_drawdown": _r(_max_drawdown(equity)),
        "exposure": _r(in_market_bars / n * 100.0, 1),
        "fee_pct": fee_pct,
        "buy_hold": {
            "total_return": _r(bh_total),
            "cagr": _r(_cagr(bh_total, n)),
            "max_drawdown": _r(_max_drawdown(bh_equity)),
        },
        "recent_trades": list(reversed(trades[-10:])),
    }
