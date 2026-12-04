"""Strategy templates: turn daily bars + parameters into per-bar signal events.

Each template computes boolean *event* series (True on the bar where the signal
happens, e.g. the bar of a golden cross). The same series drive both live
alerts (only the latest bar matters) and backtests (all bars).
"""

from dataclasses import dataclass, field
import math
from typing import Callable

from . import indicators as ind


@dataclass
class Param:
    key: str
    label: str
    default: float | str
    min: float | None = None
    max: float | None = None
    options: list[tuple[str, str]] | None = None  # for select params: (value, label)
    integer: bool = False


@dataclass
class SignalDef:
    key: str
    label: str
    side: str  # "buy" | "sell" | "info"
    emoji: str


@dataclass
class Template:
    key: str
    name: str
    category: str
    description: str
    params: list[Param]
    signals: list[SignalDef]
    compute: Callable  # (bars, params, start_index) -> dict[signal_key, list[bool]]
    detail: Callable  # (bars, params, i) -> str
    stateful: bool = False  # depends on start point (e.g. grid), live run starts at rule creation
    extra: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "category": self.category,
            "description": self.description,
            "params": [
                {
                    "key": p.key,
                    "label": p.label,
                    "default": p.default,
                    "min": p.min,
                    "max": p.max,
                    "options": [{"value": v, "label": lbl} for v, lbl in p.options] if p.options else None,
                    "integer": p.integer,
                }
                for p in self.params
            ],
            "signals": [{"key": s.key, "label": s.label, "side": s.side} for s in self.signals],
        }


def _cols(bars):
    return (
        [b.close for b in bars],
        [b.high for b in bars],
        [b.low for b in bars],
    )


def _fmt(v, nd: int = 3) -> str:
    if v is None:
        return "—"
    return f"{v:.{nd}f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def _ma(values, period: int, kind: str):
    return ind.ema(values, period) if kind == "ema" else ind.sma(values, period)


# --- 1. Moving-average cross ---


def _ma_cross(bars, p, start=0):
    closes, highs, lows = _cols(bars)
    fast = _ma(closes, int(p["fast"]), p["ma_type"])
    slow = _ma(closes, int(p["slow"]), p["ma_type"])
    golden, death = ind.cross_above(fast, slow), ind.cross_below(fast, slow)
    if float(p["adx_min"]) > 0:
        _, _, adx = ind.adx(highs, lows, closes, 14)
        ok = [a is not None and a >= float(p["adx_min"]) for a in adx]
        golden = [g and o for g, o in zip(golden, ok)]
        death = [d and o for d, o in zip(death, ok)]
    return {"golden": golden, "death": death}


def _ma_cross_detail(bars, p, i):
    closes, _, _ = _cols(bars)
    f = _ma(closes, int(p["fast"]), p["ma_type"])[i]
    s = _ma(closes, int(p["slow"]), p["ma_type"])[i]
    tag = p["ma_type"].upper()
    return f"{tag}{int(p['fast'])} {_fmt(f)} / {tag}{int(p['slow'])} {_fmt(s)}"


# --- 2. MACD cross ---


def _macd_cross(bars, p, start=0):
    closes, _, _ = _cols(bars)
    dif, dea, _ = ind.macd(closes, int(p["fast"]), int(p["slow"]), int(p["signal"]))
    golden, death = ind.cross_above(dif, dea), ind.cross_below(dif, dea)
    if p["zero_filter"] == "strict":
        golden = [g and dif[i] is not None and dif[i] < 0 for i, g in enumerate(golden)]
        death = [d and dif[i] is not None and dif[i] > 0 for i, d in enumerate(death)]
    return {"golden": golden, "death": death}


def _macd_detail(bars, p, i):
    closes, _, _ = _cols(bars)
    dif, dea, hist = ind.macd(closes, int(p["fast"]), int(p["slow"]), int(p["signal"]))
    return f"DIF {_fmt(dif[i], 4)} / DEA {_fmt(dea[i], 4)} / 柱 {_fmt(hist[i], 4)}"


# --- 3. RSI reversal ---


def _rsi_rev(bars, p, start=0):
    closes, _, _ = _cols(bars)
    r = ind.rsi(closes, int(p["period"]))
    return {
        "oversold_rebound": ind.cross_above(r, float(p["low"])),
        "overbought_fade": ind.cross_below(r, float(p["high"])),
    }


def _rsi_detail(bars, p, i):
    closes, _, _ = _cols(bars)
    r = ind.rsi(closes, int(p["period"]))
    prev = r[i - 1] if i > 0 else None
    return f"RSI{int(p['period'])} {_fmt(prev, 1)} → {_fmt(r[i], 1)}"


# --- 4. Bollinger reversion ---


def _boll(bars, p, start=0):
    closes, _, _ = _cols(bars)
    _, up, lo = ind.bollinger(closes, int(p["period"]), float(p["k"]))
    return {
        "lower_reclaim": ind.cross_above(closes, lo),
        "upper_reject": ind.cross_below(closes, up),
    }


def _boll_detail(bars, p, i):
    closes, _, _ = _cols(bars)
    mid, up, lo = ind.bollinger(closes, int(p["period"]), float(p["k"]))
    return f"上轨 {_fmt(up[i])} / 中轨 {_fmt(mid[i])} / 下轨 {_fmt(lo[i])}"


# --- 5. Donchian breakout ---


def _donchian(bars, p, start=0):
    closes, highs, lows = _cols(bars)
    up, lo = ind.donchian(highs, lows, int(p["period"]))
    return {"breakout_up": ind.cross_above(closes, up), "breakout_down": ind.cross_below(closes, lo)}


def _donchian_detail(bars, p, i):
    closes, highs, lows = _cols(bars)
    n = int(p["period"])
    up, lo = ind.donchian(highs, lows, n)
    a = ind.atr(highs, lows, closes, int(p["atr_period"]))[i]
    stop = closes[i] - float(p["atr_mult"]) * a if a is not None else None
    target = closes[i] + float(p["atr_mult"]) * a if a is not None else None
    return (
        f"{n}日高 {_fmt(up[i])} / {n}日低 {_fmt(lo[i])} · ATR {_fmt(a)}"
        f" · 多头止损参考 {_fmt(stop)} / 空头止损参考 {_fmt(target)}"
    )


# --- 6. Drawdown buy (dip from 52-week high) ---


def _dd_tiers(bars, p):
    closes, highs, _ = _cols(bars)
    dd = ind.drawdown_from_high(closes, highs, int(p["lookback"]))
    th, step = float(p["threshold"]), max(0.1, float(p["step"]))
    tiers = []
    for v in dd:
        if v is None or -v < th:
            tiers.append(0)
        else:
            tiers.append(1 + int((-v - th) // step))
    return dd, tiers


def _drawdown(bars, p, start=0):
    _, tiers = _dd_tiers(bars, p)
    dip = [False] + [tiers[i] > tiers[i - 1] for i in range(1, len(tiers))]
    return {"dip": dip}


def _drawdown_detail(bars, p, i):
    dd, tiers = _dd_tiers(bars, p)
    return f"距{int(p['lookback'])}日高点回撤 {_fmt(dd[i], 2)}%（第 {tiers[i]} 档，步长 {_fmt(float(p['step']))}%）"


# --- 7. Volatility spike ---


def _volspike(bars, p, start=0):
    closes, highs, lows = _cols(bars)
    a = ind.atr(highs, lows, closes, int(p["atr_period"]))
    k = float(p["k"])
    up, down = [False] * len(bars), [False] * len(bars)
    for i in range(1, len(bars)):
        if a[i - 1] is None or a[i - 1] <= 0:
            continue
        chg = closes[i] - closes[i - 1]
        up[i] = chg >= k * a[i - 1]
        down[i] = chg <= -k * a[i - 1]
    return {"spike_up": up, "spike_down": down}


def _volspike_detail(bars, p, i):
    closes, highs, lows = _cols(bars)
    a = ind.atr(highs, lows, closes, int(p["atr_period"]))
    prev_atr = a[i - 1] if i > 0 else None
    chg = closes[i] - closes[i - 1] if i > 0 else 0
    mult = chg / prev_atr if prev_atr else None
    return f"当日变动 {_fmt(chg)}（{_fmt(mult, 2)} × ATR{int(p['atr_period'])}，ATR={_fmt(prev_atr)}）"


# --- 8. Smart grid (geometric/arithmetic + turning-point confirmation) ---


def _grid_level(price, base, step, mode):
    if price <= 0 or base <= 0:
        return 0
    if mode == "geo":
        return math.floor(math.log(price / base) / math.log(1 + step / 100.0))
    return math.floor((price - base) / base * 100.0 / step)


def _grid_run(bars, p, start=0):
    n = len(bars)
    buy, sell = [False] * n, [False] * n
    levels: list = [None] * n
    if n == 0 or start >= n:
        return buy, sell, levels, 0.0
    base = float(p["base"]) or bars[start].close
    step = max(0.1, float(p["step_pct"]))
    confirm = max(0.0, float(p["confirm_pct"])) / 100.0
    mode = p["mode"]
    ref_level = _grid_level(bars[start].close, base, step, mode)
    pending = None  # ("buy", trough) | ("sell", peak)
    for i in range(start, n):
        b = bars[i]
        lvl = _grid_level(b.close, base, step, mode)
        levels[i] = lvl
        if i == start:
            continue
        if confirm == 0:
            if lvl < ref_level:
                buy[i], ref_level = True, lvl
            elif lvl > ref_level:
                sell[i], ref_level = True, lvl
            continue
        if pending is None:
            if lvl < ref_level:
                pending = ["buy", b.low]
            elif lvl > ref_level:
                pending = ["sell", b.high]
            continue
        if pending[0] == "buy":
            pending[1] = min(pending[1], b.low)
            if b.close >= pending[1] * (1 + confirm):
                buy[i] = True
                ref_level = _grid_level(pending[1], base, step, mode)
                pending = None
            elif lvl > ref_level:
                pending = ["sell", b.high]
        else:
            pending[1] = max(pending[1], b.high)
            if b.close <= pending[1] * (1 - confirm):
                sell[i] = True
                ref_level = _grid_level(pending[1], base, step, mode)
                pending = None
            elif lvl < ref_level:
                pending = ["buy", b.low]
    return buy, sell, levels, base


def _grid(bars, p, start=0):
    buy, sell, _, _ = _grid_run(bars, p, start)
    return {"grid_buy": buy, "grid_sell": sell}


def _grid_detail(bars, p, i, start=0):
    _, _, levels, base = _grid_run(bars, p, start)
    mode = "等比" if p["mode"] == "geo" else "等差"
    lvl = levels[i] if i < len(levels) and levels[i] is not None else 0
    return f"{mode}网格 基准 {_fmt(base)} · 步长 {_fmt(float(p['step_pct']))}% · 当前第 {lvl:+d} 档 · 拐点确认 {_fmt(float(p['confirm_pct']))}%"


# --- 9. Price percentile zone ---


def _pct_series(bars, p):
    closes, _, _ = _cols(bars)
    window = int(float(p["years"]) * 250)
    return ind.rolling_percentile(closes, window=window, min_periods=min(250, window))


def _pct_zone(bars, p, start=0):
    pct = _pct_series(bars, p)
    return {
        "enter_low": ind.cross_below(pct, float(p["low"]) + 1e-9),
        "enter_high": ind.cross_above(pct, float(p["high"]) - 1e-9),
    }


def _pct_detail(bars, p, i):
    pct = _pct_series(bars, p)
    years = _fmt(float(p["years"]))
    return f"近{years}年价格分位 {_fmt(pct[i], 1)}%（低位线 {_fmt(float(p['low']))}% / 高位线 {_fmt(float(p['high']))}%）"


MA_TYPES = [("sma", "简单均线 SMA"), ("ema", "指数均线 EMA")]

TEMPLATES: dict[str, Template] = {
    t.key: t
    for t in [
        Template(
            "ma_cross", "均线金叉/死叉", "趋势跟踪",
            "快线上穿慢线为金叉（偏多），下穿为死叉（偏空）。可用 ADX 过滤震荡市假信号。",
            [
                Param("fast", "快线周期", 20, 2, 250, integer=True),
                Param("slow", "慢线周期", 60, 3, 500, integer=True),
                Param("ma_type", "均线类型", "sma", options=MA_TYPES),
                Param("adx_min", "ADX 过滤（0=关闭）", 0, 0, 60),
            ],
            [SignalDef("golden", "金叉", "buy", "📈"), SignalDef("death", "死叉", "sell", "📉")],
            _ma_cross, _ma_cross_detail,
        ),
        Template(
            "macd_cross", "MACD 金叉/死叉", "趋势拐点",
            "DIF 上穿 DEA 为金叉，下穿为死叉。严格模式仅提示零轴下金叉、零轴上死叉。",
            [
                Param("fast", "快线 EMA", 12, 2, 100, integer=True),
                Param("slow", "慢线 EMA", 26, 3, 200, integer=True),
                Param("signal", "DEA 周期", 9, 2, 50, integer=True),
                Param("zero_filter", "零轴过滤", "none", options=[("none", "不过滤"), ("strict", "严格（零轴下金叉/零轴上死叉）")]),
            ],
            [SignalDef("golden", "MACD 金叉", "buy", "📈"), SignalDef("death", "MACD 死叉", "sell", "📉")],
            _macd_cross, _macd_detail,
        ),
        Template(
            "rsi_reversal", "RSI 超卖反弹/超买回落", "均值回归",
            "RSI 从超卖线下方回升穿越超卖线提示反弹，从超买线上方回落穿越超买线提示回调。",
            [
                Param("period", "RSI 周期", 14, 2, 100, integer=True),
                Param("low", "超卖线", 30, 1, 50),
                Param("high", "超买线", 70, 50, 99),
            ],
            [SignalDef("oversold_rebound", "超卖反弹", "buy", "🧊"), SignalDef("overbought_fade", "超买回落", "sell", "🔥")],
            _rsi_rev, _rsi_detail,
        ),
        Template(
            "boll_reversion", "布林带回归", "均值回归",
            "收盘价跌破下轨后重新站回下轨提示买点；突破上轨后跌回上轨内提示卖点。",
            [
                Param("period", "周期", 20, 5, 200, integer=True),
                Param("k", "标准差倍数", 2.0, 0.5, 4),
            ],
            [SignalDef("lower_reclaim", "站回下轨", "buy", "🧲"), SignalDef("upper_reject", "跌回上轨内", "sell", "🧱")],
            _boll, _boll_detail,
        ),
        Template(
            "donchian_breakout", "唐奇安通道突破", "突破",
            "收盘价突破前 N 日最高价（海龟入场）或跌破前 N 日最低价，附带 ATR 止损参考位。",
            [
                Param("period", "通道周期 N", 20, 5, 250, integer=True),
                Param("atr_period", "ATR 周期", 14, 2, 100, integer=True),
                Param("atr_mult", "ATR 止损倍数", 2.0, 0.5, 6),
            ],
            [SignalDef("breakout_up", "向上突破", "buy", "🚀"), SignalDef("breakout_down", "向下跌破", "sell", "🪂")],
            _donchian, _donchian_detail,
        ),
        Template(
            "drawdown_buy", "回撤分档加仓", "定投加仓",
            "距近 N 日最高点回撤达到阈值时提醒，之后每多跌一个步长再提醒一次（分档加仓）。",
            [
                Param("lookback", "高点回看天数", 250, 20, 1250, integer=True),
                Param("threshold", "首档回撤（%）", 15, 1, 90),
                Param("step", "每档步长（%）", 5, 0.5, 50),
            ],
            [SignalDef("dip", "回撤加仓档", "buy", "🪙")],
            _drawdown, _drawdown_detail,
        ),
        Template(
            "volatility_spike", "波动率异动", "异常波动",
            "当日涨跌幅超过 k 倍 ATR（前一日）时提醒，比固定百分比更能适应不同标的的波动水平。",
            [
                Param("atr_period", "ATR 周期", 14, 2, 100, integer=True),
                Param("k", "ATR 倍数", 2.0, 0.5, 10),
            ],
            [SignalDef("spike_up", "异常大涨", "info", "⚡"), SignalDef("spike_down", "异常大跌", "info", "⚠️")],
            _volspike, _volspike_detail,
        ),
        Template(
            "smart_grid", "增强网格", "网格交易",
            "等比/等差网格。价格跨越网格档位后，需从最低点反弹（或从最高点回落）确认幅度才提醒，避免单边行情中连续接刀。实时监控从规则创建日开始计算。",
            [
                Param("base", "基准价（0=用起始价）", 0, 0, None),
                Param("step_pct", "网格步长（%）", 5, 0.2, 50),
                Param("mode", "网格类型", "geo", options=[("geo", "等比"), ("arith", "等差")]),
                Param("confirm_pct", "拐点确认（%，0=到档即提醒）", 1, 0, 20),
            ],
            [SignalDef("grid_buy", "网格买入档", "buy", "🎯"), SignalDef("grid_sell", "网格卖出档", "sell", "💰")],
            _grid, _grid_detail, stateful=True,
        ),
        Template(
            "percentile_zone", "价格分位区间", "价格温度",
            "收盘价在近 N 年历史中的分位进入低位区/高位区时提醒（注意：这是价格分位，不是 PE/PB 估值分位）。",
            [
                Param("years", "回看年数", 5, 1, 10),
                Param("low", "低位线（%）", 20, 1, 50),
                Param("high", "高位线（%）", 80, 50, 99),
            ],
            [SignalDef("enter_low", "进入低位区", "buy", "🧊"), SignalDef("enter_high", "进入高位区", "sell", "🔥")],
            _pct_zone, _pct_detail,
        ),
    ]
}


def public_templates() -> list[dict]:
    return [t.to_public() for t in TEMPLATES.values()]


def normalize_params(template_key: str, raw: dict | None) -> dict:
    """Validate parameters against the template spec, filling defaults and clamping ranges."""
    tpl = TEMPLATES.get(template_key)
    if tpl is None:
        raise ValueError(f"未知的策略模板: {template_key}")
    raw = raw or {}
    out: dict = {}
    for p in tpl.params:
        val = raw.get(p.key, p.default)
        if val in (None, ""):
            val = p.default
        if p.options:
            allowed = [v for v, _ in p.options]
            out[p.key] = val if val in allowed else p.default
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"参数「{p.label}」必须是数字") from None
        if math.isnan(num) or math.isinf(num):
            raise ValueError(f"参数「{p.label}」无效")
        if p.min is not None:
            num = max(p.min, num)
        if p.max is not None:
            num = min(p.max, num)
        out[p.key] = int(round(num)) if p.integer else num
    if template_key in ("ma_cross", "macd_cross") and out["fast"] >= out["slow"]:
        raise ValueError("快线周期必须小于慢线周期")
    if "low" in out and "high" in out and out["low"] >= out["high"]:
        raise ValueError("下限阈值必须小于上限阈值")
    return out


def compute_events(template_key: str, bars: list, params: dict, start_index: int = 0) -> dict[str, list[bool]]:
    tpl = TEMPLATES[template_key]
    return tpl.compute(bars, params, start_index)


def signal_detail(template_key: str, bars: list, params: dict, i: int, start_index: int = 0) -> str:
    tpl = TEMPLATES[template_key]
    if tpl.stateful:
        return tpl.detail(bars, params, i, start_index)
    return tpl.detail(bars, params, i)


def live_signals(template_key: str, bars: list, params: dict, start_index: int = 0) -> list[dict]:
    """Signals firing on the latest bar."""
    if len(bars) < 3:
        return []
    tpl = TEMPLATES[template_key]
    events = compute_events(template_key, bars, params, start_index)
    i = len(bars) - 1
    fired = []
    for sig in tpl.signals:
        series = events.get(sig.key) or []
        if series and series[i]:
            fired.append(
                {
                    "key": sig.key,
                    "label": sig.label,
                    "side": sig.side,
                    "emoji": sig.emoji,
                    "date": bars[i].date,
                    "detail": signal_detail(template_key, bars, params, i, start_index),
                }
            )
    return fired


def describe_rule(template_key: str, params: dict) -> str:
    tpl = TEMPLATES.get(template_key)
    if not tpl:
        return template_key
    bits = []
    for p in tpl.params:
        v = params.get(p.key, p.default)
        if p.options:
            v = dict(p.options).get(v, v)
        else:
            v = _fmt(float(v), 2)
        bits.append(f"{v}")
    return f"{tpl.name}（{' / '.join(bits)}）"
