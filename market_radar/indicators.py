"""Pure-Python technical indicators.

Every function returns a list aligned with its input; positions without enough
history are ``None``. Conventions follow TradingView / 通达信 where they differ:
- RSI and ATR use Wilder smoothing (RMA).
- MACD uses EMA(12/26) and DEA = EMA(9) of DIF; histogram = (DIF - DEA) * 2 (A-share style).
- KDJ uses RSV(9) with 1/3 smoothing, K/D seeded at 50.
"""

from bisect import bisect_right, insort
import math

Series = list  # list[float | None]


def _first_valid(values: Series) -> int:
    for i, v in enumerate(values):
        if v is not None:
            return i
    return len(values)


def sma(values: Series, period: int) -> Series:
    out: Series = [None] * len(values)
    total = 0.0
    count = 0
    window: list[float] = []
    for i, v in enumerate(values):
        if v is None:
            window.clear()
            total = 0.0
            count = 0
            continue
        window.append(v)
        total += v
        count += 1
        if count > period:
            total -= window.pop(0)
            count -= 1
        if count == period:
            out[i] = total / period
    return out


def ema(values: Series, period: int) -> Series:
    """EMA seeded with the SMA of the first ``period`` valid values."""
    out: Series = [None] * len(values)
    start = _first_valid(values)
    if len(values) - start < period:
        return out
    alpha = 2.0 / (period + 1)
    seed = sum(values[start:start + period]) / period
    idx = start + period - 1
    out[idx] = seed
    prev = seed
    for i in range(idx + 1, len(values)):
        v = values[i]
        if v is None:
            out[i] = prev
            continue
        prev = alpha * v + (1 - alpha) * prev
        out[i] = prev
    return out


def rma(values: Series, period: int) -> Series:
    """Wilder's moving average (alpha = 1/period), SMA-seeded."""
    out: Series = [None] * len(values)
    start = _first_valid(values)
    if len(values) - start < period:
        return out
    seed = sum(values[start:start + period]) / period
    idx = start + period - 1
    out[idx] = seed
    prev = seed
    for i in range(idx + 1, len(values)):
        v = values[i] if values[i] is not None else prev
        prev = (prev * (period - 1) + v) / period
        out[i] = prev
    return out


def macd(closes: Series, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Series, Series, Series]:
    ef, es = ema(closes, fast), ema(closes, slow)
    dif: Series = [a - b if a is not None and b is not None else None for a, b in zip(ef, es)]
    dea = ema(dif, signal)
    hist: Series = [
        (d - e) * 2 if d is not None and e is not None else None for d, e in zip(dif, dea)
    ]
    return dif, dea, hist


def rsi(closes: Series, period: int = 14) -> Series:
    n = len(closes)
    out: Series = [None] * n
    if n <= period:
        return out
    gains = [0.0] * n
    losses = [0.0] * n
    for i in range(1, n):
        ch = closes[i] - closes[i - 1]
        gains[i] = max(ch, 0.0)
        losses[i] = max(-ch, 0.0)
    avg_g = sum(gains[1:period + 1]) / period
    avg_l = sum(losses[1:period + 1]) / period

    def _val(g: float, lo: float) -> float:
        if lo == 0:
            return 100.0 if g > 0 else 50.0
        return 100.0 - 100.0 / (1 + g / lo)

    out[period] = _val(avg_g, avg_l)
    for i in range(period + 1, n):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out[i] = _val(avg_g, avg_l)
    return out


def stdev(values: Series, period: int) -> Series:
    out: Series = [None] * len(values)
    for i in range(period - 1, len(values)):
        win = values[i - period + 1:i + 1]
        if any(v is None for v in win):
            continue
        m = sum(win) / period
        out[i] = math.sqrt(sum((v - m) ** 2 for v in win) / period)  # population, like TV/通达信
    return out


def bollinger(closes: Series, period: int = 20, k: float = 2.0) -> tuple[Series, Series, Series]:
    mid = sma(closes, period)
    sd = stdev(closes, period)
    upper: Series = [m + k * s if m is not None and s is not None else None for m, s in zip(mid, sd)]
    lower: Series = [m - k * s if m is not None and s is not None else None for m, s in zip(mid, sd)]
    return mid, upper, lower


def true_range(highs: Series, lows: Series, closes: Series) -> Series:
    out: Series = []
    for i in range(len(closes)):
        if i == 0:
            out.append(highs[0] - lows[0])
            continue
        pc = closes[i - 1]
        out.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)))
    return out


def atr(highs: Series, lows: Series, closes: Series, period: int = 14) -> Series:
    return rma(true_range(highs, lows, closes), period)


def highest(values: Series, period: int) -> Series:
    out: Series = [None] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = max(values[i - period + 1:i + 1])
    return out


def lowest(values: Series, period: int) -> Series:
    out: Series = [None] * len(values)
    for i in range(period - 1, len(values)):
        out[i] = min(values[i - period + 1:i + 1])
    return out


def shift(values: Series, n: int = 1) -> Series:
    if n <= 0:
        return list(values)
    return [None] * n + list(values[:-n])


def donchian(highs: Series, lows: Series, period: int = 20) -> tuple[Series, Series]:
    """Upper/lower channel of the *previous* ``period`` bars (excludes current bar)."""
    return shift(highest(highs, period)), shift(lowest(lows, period))


def kdj(highs: Series, lows: Series, closes: Series, n: int = 9, m1: int = 3, m2: int = 3) -> tuple[Series, Series, Series]:
    hh, ll = highest(highs, n), lowest(lows, n)
    k_out: Series = [None] * len(closes)
    d_out: Series = [None] * len(closes)
    j_out: Series = [None] * len(closes)
    k_prev = d_prev = 50.0
    for i in range(len(closes)):
        if hh[i] is None:
            continue
        span = hh[i] - ll[i]
        rsv = (closes[i] - ll[i]) / span * 100.0 if span > 0 else 50.0
        k_prev = ((m1 - 1) * k_prev + rsv) / m1
        d_prev = ((m2 - 1) * d_prev + k_prev) / m2
        k_out[i], d_out[i], j_out[i] = k_prev, d_prev, 3 * k_prev - 2 * d_prev
    return k_out, d_out, j_out


def adx(highs: Series, lows: Series, closes: Series, period: int = 14) -> tuple[Series, Series, Series]:
    """Return (+DI, -DI, ADX)."""
    n = len(closes)
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm[i] = up if up > down and up > 0 else 0.0
        minus_dm[i] = down if down > up and down > 0 else 0.0
    tr = true_range(highs, lows, closes)
    tr_s, p_s, m_s = rma(tr[1:], period), rma(plus_dm[1:], period), rma(minus_dm[1:], period)
    pdi: Series = [None] * n
    mdi: Series = [None] * n
    dx: Series = [None] * n
    for j in range(len(tr_s)):
        if tr_s[j] is None or tr_s[j] == 0:
            continue
        p = 100.0 * p_s[j] / tr_s[j]
        m = 100.0 * m_s[j] / tr_s[j]
        pdi[j + 1], mdi[j + 1] = p, m
        dx[j + 1] = 100.0 * abs(p - m) / (p + m) if (p + m) > 0 else 0.0
    return pdi, mdi, rma(dx, period)


def roc(closes: Series, period: int) -> Series:
    out: Series = [None] * len(closes)
    for i in range(period, len(closes)):
        base = closes[i - period]
        if base:
            out[i] = (closes[i] / base - 1) * 100.0
    return out


def drawdown_from_high(closes: Series, highs: Series, lookback: int = 250) -> Series:
    """Percent distance (<= 0) of close from the highest high in the last ``lookback`` bars."""
    out: Series = [None] * len(closes)
    for i in range(len(closes)):
        lo = max(0, i - lookback + 1)
        peak = max(highs[lo:i + 1])
        if peak > 0:
            out[i] = (closes[i] / peak - 1) * 100.0
    return out


def historical_volatility(closes: Series, period: int = 20, annualize: int = 252) -> Series:
    """Annualized close-to-close volatility in percent."""
    rets: Series = [None] + [
        math.log(closes[i] / closes[i - 1]) if closes[i - 1] and closes[i] else None
        for i in range(1, len(closes))
    ]
    out: Series = [None] * len(closes)
    for i in range(period, len(closes)):
        win = rets[i - period + 1:i + 1]
        if any(v is None for v in win):
            continue
        m = sum(win) / period
        var = sum((v - m) ** 2 for v in win) / (period - 1)
        out[i] = math.sqrt(var) * math.sqrt(annualize) * 100.0
    return out


def volume_ratio(volumes: Series, period: int = 5) -> Series:
    """Today's volume / average of the previous ``period`` bars."""
    out: Series = [None] * len(volumes)
    for i in range(period, len(volumes)):
        avg = sum(volumes[i - period:i]) / period
        if avg > 0:
            out[i] = volumes[i] / avg
    return out


def rolling_percentile(values: Series, window: int = 1250, min_periods: int = 120) -> Series:
    """Percentile rank (0..100) of each value within its trailing window (inclusive)."""
    out: Series = [None] * len(values)
    sorted_win: list[float] = []
    for i, v in enumerate(values):
        insort(sorted_win, v)
        if i >= window:
            old = values[i - window]
            idx = bisect_right(sorted_win, old) - 1
            sorted_win.pop(idx)
        if len(sorted_win) >= min_periods:
            out[i] = bisect_right(sorted_win, v) / len(sorted_win) * 100.0
    return out


# --- Signal primitives ---


def cross_above(a: Series, b) -> list[bool]:
    """True on bars where ``a`` crosses above ``b`` (series or constant)."""
    bs = b if isinstance(b, list) else [b] * len(a)
    out = [False] * len(a)
    for i in range(1, len(a)):
        if None in (a[i], a[i - 1], bs[i], bs[i - 1]):
            continue
        out[i] = a[i - 1] <= bs[i - 1] and a[i] > bs[i]
    return out


def cross_below(a: Series, b) -> list[bool]:
    bs = b if isinstance(b, list) else [b] * len(a)
    out = [False] * len(a)
    for i in range(1, len(a)):
        if None in (a[i], a[i - 1], bs[i], bs[i - 1]):
            continue
        out[i] = a[i - 1] >= bs[i - 1] and a[i] < bs[i]
    return out


def snapshot(bars: list, *, close_only: bool = False) -> dict:
    """Latest-bar indicator dashboard used by the UI and push messages.

    When ``close_only=True`` (e.g. off-exchange public funds with only daily NAV),
    high/low-dependent indicators (ATR, KDJ, ADX) are omitted to avoid distortion.
    """
    if len(bars) < 30:
        return {}
    closes = [b.close for b in bars]
    highs = [b.high for b in bars]
    lows = [b.low for b in bars]
    vols = [b.volume for b in bars]
    c = closes[-1]

    def last(series: Series, nd: int = 2):
        v = series[-1] if series else None
        return round(v, nd) if v is not None else None

    ma20, ma60, ma120 = last(sma(closes, 20), 4), last(sma(closes, 60), 4), last(sma(closes, 120), 4)
    dif, dea, hist = macd(closes)
    _, up, lo = bollinger(closes)
    atr14 = None if close_only else last(atr(highs, lows, closes, 14), 4)
    k, d, j = ([None], [None], [None]) if close_only else kdj(highs, lows, closes)
    _, _, adx14 = ([None], [None], [None]) if close_only else adx(highs, lows, closes)

    trend = "震荡"
    if ma20 and ma60:
        if c > ma20 > ma60:
            trend = "多头"
        elif c < ma20 < ma60:
            trend = "空头"
    macd_state = None
    if dif[-1] is not None and dea[-1] is not None:
        macd_state = ("金叉区" if dif[-1] >= dea[-1] else "死叉区") + ("·零轴上" if dif[-1] >= 0 else "·零轴下")
    pct_b = None
    if up[-1] is not None and lo[-1] is not None and up[-1] > lo[-1]:
        pct_b = round((c - lo[-1]) / (up[-1] - lo[-1]) * 100.0, 1)

    ret_20d = round((c / closes[-21] - 1.0) * 100.0, 2) if len(closes) >= 21 and closes[-21] > 0 else None
    ret_60d = round((c / closes[-61] - 1.0) * 100.0, 2) if len(closes) >= 61 and closes[-61] > 0 else None
    ret_250d = round((c / closes[-251] - 1.0) * 100.0, 2) if len(closes) >= 251 and closes[-251] > 0 else None

    ma250_dev = None
    dca_label = None
    if len(closes) >= 120:
        win = closes[-250:] if len(closes) >= 250 else closes[-120:]
        ma_long = sum(win) / len(win)
        if ma_long > 0:
            dev = (c / ma_long - 1.0) * 100.0
            ma250_dev = round(dev, 1)
            if dev <= -15.0:
                dca_label = "加倍 2.0x"
            elif dev <= -5.0:
                dca_label = "加大 1.5x"
            elif dev >= 15.0:
                dca_label = "减投 0.5x"
            else:
                dca_label = "常规 1.0x"

    # 1-year fund risk metrics: max drawdown, annualized volatility, Sharpe ratio (rf=2.0%).
    win_1y = closes[-250:] if len(closes) >= 60 else closes
    max_dd_1y = None
    ann_vol_1y = None
    sharpe_1y = None
    if len(win_1y) >= 30:
        peak = 0.0
        mdd = 0.0
        for v in win_1y:
            if v > peak:
                peak = v
            if peak > 0:
                dd_v = (v / peak - 1.0) * 100.0
                if dd_v < mdd:
                    mdd = dd_v
        max_dd_1y = round(mdd, 2)

        d_rets = [
            (win_1y[i] / win_1y[i - 1] - 1.0)
            for i in range(1, len(win_1y))
            if win_1y[i - 1] > 0
        ]
        if len(d_rets) >= 20:
            mean_r = sum(d_rets) / len(d_rets)
            var_r = sum((r - mean_r) ** 2 for r in d_rets) / (len(d_rets) - 1)
            vol = math.sqrt(var_r) * math.sqrt(252.0) * 100.0
            ann_vol_1y = round(vol, 1)
            if vol > 0.1 and win_1y[0] > 0:
                years = (len(win_1y) - 1) / 252.0
                if years >= 0.25:
                    ann_ret = ((win_1y[-1] / win_1y[0]) ** (1.0 / years) - 1.0) * 100.0
                    sharpe_1y = round((ann_ret - 2.0) / vol, 2)

    vol_ratio_val = None
    if not close_only and len(vols) >= 6 and any(vols[-6:]):
        vr_series = volume_ratio(vols, 5)
        if vols[-1] > 0:
            vol_ratio_val = last(vr_series, 2)
        elif len(vols) >= 7 and vols[-2] > 0 and vr_series[-2] is not None:
            vol_ratio_val = round(vr_series[-2], 2)

    return {
        "date": bars[-1].date,
        "close": c,
        "close_only": bool(close_only),
        "ma20": ma20,
        "ma60": ma60,
        "ma120": ma120,
        "trend": trend,
        "rsi14": last(rsi(closes, 14), 1),
        "macd_dif": last(dif, 4),
        "macd_dea": last(dea, 4),
        "macd_hist": last(hist, 4),
        "macd_state": macd_state,
        "boll_pct_b": pct_b,
        "atr14": atr14,
        "atr_pct": round(atr14 / c * 100.0, 2) if atr14 and c else None,
        "kdj_k": last(k, 1),
        "kdj_d": last(d, 1),
        "kdj_j": last(j, 1),
        "adx14": last(adx14, 1),
        "hv20": last(historical_volatility(closes, 20), 1),
        "drawdown_52w": last(drawdown_from_high(closes, highs, 250), 2),
        "ret_20d": ret_20d,
        "ret_60d": ret_60d,
        "ret_250d": ret_250d,
        "ma250_dev": ma250_dev,
        "dca_label": dca_label,
        "max_dd_1y": max_dd_1y,
        "ann_vol_1y": ann_vol_1y,
        "sharpe_1y": sharpe_1y,
        "high_20": max(highs[-21:-1]) if len(highs) > 21 else None,
        "low_20": min(lows[-21:-1]) if len(lows) > 21 else None,
        "vol_ratio": vol_ratio_val,
        "bars": len(bars),
    }
