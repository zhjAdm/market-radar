"""Replay watchlist templates against frozen domestic exchange data."""
from datetime import datetime, time

from ..providers import Bar
from ..strategies import TEMPLATES, compute_events, is_template_applicable, normalize_params
from .engine import BacktestEngine, MarketDataSnapshot, RunConfig
from .models import AssetClass, CN_TZ, OrderSide, Signal


def run_watch(snapshot: MarketDataSnapshot, cfg: RunConfig, params: dict):
    iid = params["instrument_id"]
    inst = snapshot.instruments.get(iid)
    if not inst or inst.asset_class not in (AssetClass.A_SHARE, AssetClass.ETF):
        raise ValueError("请选择快照内的 A 股或场内 ETF")
    key = params["template"]
    if not is_template_applicable(key, "cn"):
        raise ValueError("该策略不支持场内交易")
    tpl = TEMPLATES[key]
    if not {"buy", "sell"} <= {s.side for s in tpl.signals}:
        raise ValueError("策略需同时具有买卖信号")
    normalized = normalize_params(key, params.get("settings"))
    series = sorted((b for (k, d), b in snapshot.bars.items()
                     if k == iid and d <= cfg.end_date and not b.suspended), key=lambda b: b.trade_date)
    bars = [Bar(b.trade_date.isoformat(), float(b.open), float(b.high), float(b.low),
                float(b.close), float(b.volume)) for b in series]
    days = {b.trade_date: i for i, b in enumerate(series) if b.trade_date >= cfg.start_date}
    if len(days) < 2:
        raise ValueError("所选区间的可用日线不足")
    first = min(days)
    events = compute_events(key, bars, normalized, days[first])

    def position_signal(day, snap, ledger, calendar):
        if day not in days:
            return []
        shares = ledger.total_shares(iid)
        side = "sell" if shares else "buy"
        if not any(events[s.key][days[day]] for s in tpl.signals if s.side == side):
            return []
        return [Signal(f"{key}_{day}", iid, OrderSide.SELL if shares else OrderSide.BUY,
                       datetime.combine(day, time(15), CN_TZ),
                       target_shares=shares if shares else None,
                       target_amount=None if shares else ledger.cash.available, reason=key)]

    report = BacktestEngine(snapshot, cfg).run([], on_eod_signals=position_signal)
    benchmark = BacktestEngine(snapshot, cfg).run([
        Signal("hold", iid, OrderSide.BUY, datetime.combine(first, time(15), CN_TZ),
               target_amount=cfg.initial_cash)
    ])
    if not benchmark.fills:
        raise ValueError("持有基准未成交，请检查资金、快照日期和交易限制")
    m = benchmark.metrics
    report.metrics.update(
        benchmark_name=f"{iid} 买入持有", benchmark_return_pct=m["total_return_pct"],
        benchmark_max_drawdown_pct=m["max_drawdown_pct"],
        excess_return_pct=round(float(report.metrics["total_return_pct"]) - float(m["total_return_pct"]), 4),
        benchmark_nav=[dict(nav_date=n.nav_date.isoformat(), unit_nav=str(n.unit_nav)) for n in benchmark.nav_actual],
    )
    return report, dict(instrument_id=iid, template=key, settings=normalized)
