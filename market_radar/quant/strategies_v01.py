"""P0 baseline strategies for V0.1b: Buy-and-Hold and Regular DCA (with defer/skip policy)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from .engine import CalendarService, MarketDataSnapshot
from .models import (
    AssetClass,
    CN_TZ,
    D,
    ExternalCashFlow,
    Instrument,
    OrderSide,
    Signal,
    ZERO,
    q_money,
)


def _side_for_asset(inst: Instrument) -> OrderSide:
    return OrderSide.SUBSCRIBE if inst.asset_class == AssetClass.MUTUAL_FUND else OrderSide.BUY


def _first_open_on_or_after(calendar: CalendarService, cal_name: str, d: date, end_date: date) -> date | None:
    cur = d
    while cur <= end_date:
        if calendar.is_open(cal_name, cur):
            return cur
        cur += timedelta(days=1)
    return None


@dataclass(frozen=True)
class StrategyPlan:
    signals: list[Signal]
    external_cash_flows: list[ExternalCashFlow]
    strategy_name: str
    params: dict


def build_buy_and_hold_plan(
    snapshot: MarketDataSnapshot,
    allocations: dict[str, Decimal],
    start_date: date,
    end_date: date,
    total_budget: Decimal,
    *,
    calendar: CalendarService | None = None,
) -> StrategyPlan:
    """Build a one-shot Buy-and-Hold plan across one or more instruments (A-share / ETF / Fund).

    ``allocations`` maps ``instrument_id -> weight`` (sum <= 1.0).
    """
    cal = calendar or CalendarService()
    signals: list[Signal] = []
    seq = 0
    for iid, weight in sorted(allocations.items()):
        if weight <= ZERO:
            continue
        inst = snapshot.instruments[iid]
        first_day = _first_open_on_or_after(cal, inst.calendar, start_date, end_date)
        if first_day is None:
            continue
        amt = q_money(D(total_budget) * D(weight))
        if amt <= ZERO:
            continue
        seq += 1
        sig_time = datetime(first_day.year, first_day.month, first_day.day, 9, 35, tzinfo=CN_TZ)
        signals.append(
            Signal(
                signal_id=f"bh_{seq:04d}",
                instrument_id=iid,
                side=_side_for_asset(inst),
                signal_time=sig_time,
                target_amount=amt,
                reason="buy_and_hold_entry",
                defer_on_block=True,
            )
        )
    return StrategyPlan(
        signals=signals,
        external_cash_flows=[],
        strategy_name="buy_and_hold",
        params={"allocations": {k: str(v) for k, v in sorted(allocations.items())}, "total_budget": str(total_budget)},
    )


def build_regular_dca_plan(
    snapshot: MarketDataSnapshot,
    instrument_id: str,
    start_date: date,
    end_date: date,
    amount_per_period: Decimal,
    *,
    frequency: str = "monthly",  # "monthly" | "weekly"
    day_of_month: int = 1,
    weekday: int = 0,  # 0=Mon..4=Fri
    on_blocked: str = "defer",  # "defer" | "skip"
    first_period_from_initial_cash: bool = True,
    calendar: CalendarService | None = None,
) -> StrategyPlan:
    """Build a Regular DCA plan with matched external cash flows and defer/skip handling."""
    cal = calendar or CalendarService()
    inst = snapshot.instruments[instrument_id]
    amt = q_money(D(amount_per_period))
    defer = on_blocked == "defer"

    # Determine scheduled nominal dates
    scheduled_dates: list[date] = []
    if frequency == "monthly":
        y, m = start_date.year, start_date.month
        while True:
            # Clamp day_of_month to valid date in month
            next_m_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
            last_dom = (date(next_m_y, next_m, 1) - timedelta(days=1)).day
            nom = date(y, m, min(max(1, day_of_month), last_dom))
            if nom > end_date:
                break
            if nom >= start_date:
                open_d = _first_open_on_or_after(cal, inst.calendar, nom, end_date)
                if open_d is not None and (not scheduled_dates or open_d != scheduled_dates[-1]):
                    scheduled_dates.append(open_d)
            y, m = next_m_y, next_m
    elif frequency == "weekly":
        cur = start_date
        while cur <= end_date:
            if cur.weekday() == weekday:
                open_d = _first_open_on_or_after(cal, inst.calendar, cur, end_date)
                if open_d is not None and (not scheduled_dates or open_d != scheduled_dates[-1]):
                    scheduled_dates.append(open_d)
            cur += timedelta(days=1)
    else:
        raise ValueError(f"Unsupported DCA frequency: {frequency}")

    signals: list[Signal] = []
    flows: list[ExternalCashFlow] = []
    side = _side_for_asset(inst)

    for idx, d in enumerate(scheduled_dates, start=1):
        if idx > 1 or not first_period_from_initial_cash:
            flows.append(
                ExternalCashFlow(
                    flow_id=f"dca_cf_{idx:04d}_{d.isoformat()}",
                    flow_date=d,
                    amount=amt,
                    description=f"Regular DCA deposit #{idx}",
                )
            )
        sig_time = datetime(d.year, d.month, d.day, 9, 35, tzinfo=CN_TZ)
        signals.append(
            Signal(
                signal_id=f"dca_sig_{idx:04d}_{d.isoformat()}",
                instrument_id=instrument_id,
                side=side,
                signal_time=sig_time,
                target_amount=amt,
                reason=f"regular_dca_{frequency}_#{idx}",
                defer_on_block=defer,
            )
        )

    return StrategyPlan(
        signals=signals,
        external_cash_flows=flows,
        strategy_name="regular_dca",
        params={
            "instrument_id": instrument_id,
            "amount_per_period": str(amt),
            "frequency": frequency,
            "day_of_month": day_of_month,
            "weekday": weekday,
            "on_blocked": on_blocked,
        },
    )
