"""Smart DCA (MA-deviation & Valuation-percentile) with L2 same-capital Regular DCA benchmark."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .engine import BacktestEngine, CalendarService, MarketDataSnapshot, RunConfig, RunReport
from .models import AssetClass, CN_TZ, D, ExternalCashFlow, Instrument, ONE, OrderSide, Signal, ZERO, q_money
from .strategies_v01 import _first_open_on_or_after, _side_for_asset
from .v02_valuation import IndexValuationRecord, compute_valuation_summary


@dataclass(frozen=True)
class SmartDcaConfig:
    instrument_id: str
    base_amount: Decimal
    mode: str = "ma_deviation"  # "ma_deviation" | "valuation_percentile"
    frequency: str = "monthly"  # "monthly" | "weekly"
    day_of_month: int = 1
    weekday: int = 0
    ma_period: int = 20
    low_pct: Decimal = D("3")  # -3% below MA -> 1.5x
    deep_pct: Decimal = D("8")  # -8% below MA -> 2.0x
    high_pct: Decimal = D("5")  # +5% above MA -> 0.5x
    on_blocked: str = "defer"  # "defer" | "skip"


def _scheduled_open_dates(
    cal: CalendarService,
    cal_name: str,
    start_date: date,
    end_date: date,
    frequency: str,
    day_of_month: int,
    weekday: int,
) -> list[date]:
    out: list[date] = []
    if frequency == "monthly":
        y, m = start_date.year, start_date.month
        while True:
            ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
            last_dom = (date(ny, nm, 1) - timedelta(days=1)).day
            nom = date(y, m, min(max(1, day_of_month), last_dom))
            if nom > end_date:
                break
            if nom >= start_date:
                od = _first_open_on_or_after(cal, cal_name, nom, end_date)
                if od is not None and (not out or od != out[-1]):
                    out.append(od)
            y, m = ny, nm
    elif frequency == "weekly":
        cur = start_date
        while cur <= end_date:
            if cur.weekday() == weekday:
                od = _first_open_on_or_after(cal, cal_name, cur, end_date)
                if od is not None and (not out or od != out[-1]):
                    out.append(od)
            cur += timedelta(days=1)
    else:
        raise ValueError(f"Unsupported frequency: {frequency}")
    return out


def _pit_price_series(snapshot: MarketDataSnapshot, inst: Instrument, as_of_dt: datetime) -> list[Decimal]:
    if inst.asset_class == AssetClass.MUTUAL_FUND:
        rows = [
            (d, r.nav)
            for (iid, d), r in snapshot.fund_navs.items()
            if iid == inst.instrument_id and d <= as_of_dt.date() and r.available_at <= as_of_dt
        ]
    else:
        rows = [
            (d, b.close)
            for (iid, d), b in snapshot.bars.items()
            if iid == inst.instrument_id and d <= as_of_dt.date() and not b.suspended
        ]
    rows.sort(key=lambda x: x[0])
    return [v for _, v in rows]


def _multiplier_for_date(
    snapshot: MarketDataSnapshot,
    inst: Instrument,
    d: date,
    cfg: SmartDcaConfig,
    valuation_records: list[IndexValuationRecord] | None = None,
) -> tuple[Decimal, str]:
    decision_dt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=CN_TZ)
    if cfg.mode == "valuation_percentile" and valuation_records:
        summary = compute_valuation_summary(valuation_records, decision_dt)
        if summary is None:
            return ONE, "val_warmup_1.0x"
        if summary.pe_percentile <= D("20"):
            return D("2.0"), f"pe_pct={summary.pe_percentile}%_2.0x"
        if summary.pe_percentile <= D("35"):
            return D("1.5"), f"pe_pct={summary.pe_percentile}%_1.5x"
        if summary.pe_percentile >= D("80"):
            return D("0.5"), f"pe_pct={summary.pe_percentile}%_0.5x"
        return ONE, f"pe_pct={summary.pe_percentile}%_1.0x"

    # Default: MA deviation using strictly PIT history prior to today's decision
    series = _pit_price_series(snapshot, inst, decision_dt)
    if len(series) < cfg.ma_period:
        return ONE, f"ma{cfg.ma_period}_warmup_1.0x"
    cur = series[-1]
    ma = sum(series[-cfg.ma_period :], ZERO) / D(cfg.ma_period)
    if ma <= ZERO:
        return ONE, "ma_zero_1.0x"
    dev_pct = ((cur / ma) - ONE) * D("100")
    if dev_pct <= -cfg.deep_pct:
        return D("2.0"), f"dev={dev_pct.quantize(D('0.01'))}%_2.0x"
    if dev_pct <= -cfg.low_pct:
        return D("1.5"), f"dev={dev_pct.quantize(D('0.01'))}%_1.5x"
    if dev_pct >= cfg.high_pct:
        return D("0.5"), f"dev={dev_pct.quantize(D('0.01'))}%_0.5x"
    return ONE, f"dev={dev_pct.quantize(D('0.01'))}%_1.0x"


def run_smart_dca_with_benchmark(
    snapshot: MarketDataSnapshot,
    run_cfg: RunConfig,
    dca_cfg: SmartDcaConfig,
    *,
    valuation_records: list[IndexValuationRecord] | None = None,
    calendar: CalendarService | None = None,
) -> dict[str, Any]:
    """Run Smart DCA and compare against a same-date, same-total-capital Regular DCA benchmark (L2)."""
    cal = calendar or CalendarService()
    inst = snapshot.instruments[dca_cfg.instrument_id]
    dates = _scheduled_open_dates(
        cal, inst.calendar, run_cfg.start_date, run_cfg.end_date,
        dca_cfg.frequency, dca_cfg.day_of_month, dca_cfg.weekday,
    )
    if not dates:
        raise ValueError("所选区间内没有可用的定投日")

    side = _side_for_asset(inst)
    defer = dca_cfg.on_blocked == "defer"

    smart_signals: list[Signal] = []
    smart_flows: list[ExternalCashFlow] = []
    installment_amounts: list[Decimal] = []
    schedule_log: list[dict[str, str]] = []

    for idx, d in enumerate(dates, start=1):
        mult, reason = _multiplier_for_date(snapshot, inst, d, dca_cfg, valuation_records)
        amt = q_money(D(dca_cfg.base_amount) * mult)
        installment_amounts.append(amt)
        schedule_log.append({"date": d.isoformat(), "multiplier": str(mult), "amount": str(amt), "reason": reason})
        if idx > 1:
            smart_flows.append(
                ExternalCashFlow(f"sdca_cf_{idx:04d}_{d.isoformat()}", d, amt, f"Smart DCA #{idx} ({mult}x)")
            )
        smart_signals.append(
            Signal(
                signal_id=f"sdca_sig_{idx:04d}_{d.isoformat()}",
                instrument_id=inst.instrument_id,
                side=side,
                signal_time=datetime(d.year, d.month, d.day, 9, 35, tzinfo=CN_TZ),
                target_amount=amt,
                reason=reason,
                defer_on_block=defer,
            )
        )

    # First installment comes from initial_cash so total invested == sum(installment_amounts)
    smart_run_cfg = RunConfig(
        run_name=run_cfg.run_name,
        start_date=run_cfg.start_date,
        end_date=run_cfg.end_date,
        initial_cash=installment_amounts[0],
        fill_price_mode=run_cfg.fill_price_mode,
        slippage_bps=run_cfg.slippage_bps,
        max_participation_rate=run_cfg.max_participation_rate,
        rights_policy=run_cfg.rights_policy,
        idle_cash_annual_rate=run_cfg.idle_cash_annual_rate,
        risk_free_annual_rate=run_cfg.risk_free_annual_rate,
        rule_overrides=run_cfg.rule_overrides,
        degradation_notes=run_cfg.degradation_notes,
    )
    report = BacktestEngine(snapshot, smart_run_cfg, calendar=cal).run(
        smart_signals, external_cash_flows=smart_flows
    )

    # L2 Benchmark: Regular DCA on the exact same dates totaling the exact same external capital
    total_invested = sum(installment_amounts, ZERO)
    eq_amt = q_money(total_invested / D(len(dates)))
    bm_amounts = [eq_amt] * len(dates)
    # Adjust last installment by pennies so sum(bm_amounts) == total_invested exactly
    bm_amounts[-1] += total_invested - sum(bm_amounts, ZERO)

    bm_signals: list[Signal] = []
    bm_flows: list[ExternalCashFlow] = []
    for idx, (d, b_amt) in enumerate(zip(dates, bm_amounts), start=1):
        if idx > 1:
            bm_flows.append(
                ExternalCashFlow(f"bm_dca_cf_{idx:04d}_{d.isoformat()}", d, b_amt, f"Regular DCA benchmark #{idx}")
            )
        bm_signals.append(
            Signal(
                signal_id=f"bm_dca_sig_{idx:04d}_{d.isoformat()}",
                instrument_id=inst.instrument_id,
                side=side,
                signal_time=datetime(d.year, d.month, d.day, 9, 35, tzinfo=CN_TZ),
                target_amount=b_amt,
                reason="regular_dca_benchmark",
                defer_on_block=defer,
            )
        )

    bm_cfg = RunConfig(
        run_name=f"{run_cfg.run_name}_bm_regular_dca",
        start_date=run_cfg.start_date,
        end_date=run_cfg.end_date,
        initial_cash=bm_amounts[0],
        fill_price_mode=run_cfg.fill_price_mode,
        slippage_bps=run_cfg.slippage_bps,
        max_participation_rate=run_cfg.max_participation_rate,
        rights_policy=run_cfg.rights_policy,
        idle_cash_annual_rate=run_cfg.idle_cash_annual_rate,
        risk_free_annual_rate=run_cfg.risk_free_annual_rate,
        rule_overrides=run_cfg.rule_overrides,
        degradation_notes=run_cfg.degradation_notes,
    )
    bm_report = BacktestEngine(snapshot, bm_cfg, calendar=cal).run(
        bm_signals, external_cash_flows=bm_flows
    )

    smart_xirr = report.metrics.get("xirr_pct")
    bm_xirr = bm_report.metrics.get("xirr_pct")
    xirr_delta = (
        round(float(smart_xirr) - float(bm_xirr), 4)
        if smart_xirr is not None and bm_xirr is not None
        else None
    )

    report.metrics["total_invested"] = str(total_invested)
    report.metrics["installment_count"] = len(dates)
    report.metrics["benchmark_name"] = f"同日同额普通定投（共 {len(dates)} 期，总投入 ¥{total_invested}）"
    report.metrics["benchmark_ending_equity"] = bm_report.metrics["ending_equity"]
    report.metrics["benchmark_return_pct"] = bm_report.metrics["total_return_pct"]
    report.metrics["benchmark_xirr_pct"] = bm_xirr
    report.metrics["xirr_excess_pct"] = xirr_delta
    report.metrics["benchmark_nav"] = [
        {"nav_date": n.nav_date.isoformat(), "unit_nav": str(n.unit_nav)}
        for n in bm_report.nav_actual
    ]

    return {
        "report": report,
        "benchmark_report": bm_report,
        "schedule_log": schedule_log,
        "verification_level": "L2",
    }
