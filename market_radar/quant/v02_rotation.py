"""ETF relative-strength rotation laboratory with PIT eligibility, MA trend filter, and L2 benchmark."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .engine import BacktestEngine, CalendarService, MarketDataSnapshot, RunConfig, RunReport
from .ledger import Ledger
from .models import AssetClass, CN_TZ, D, ONE, OrderSide, OrderStatus, Signal, ZERO, q_money
from .strategies_v01 import build_buy_and_hold_plan


@dataclass(frozen=True)
class EtfRotationConfig:
    pool_instrument_ids: tuple[str, ...] = ()  # empty => all ETFs in snapshot
    lookback_days: int = 20
    rebalance_freq: str = "monthly"  # "monthly" | "weekly"
    top_k: int = 2
    ma_trend_filter: int = 20  # 0 to disable; close >= MA(ma_trend_filter) required
    min_listing_days: int = 20
    min_avg_volume: Decimal = ZERO


def _is_rebalance_day(today: date, prev_rebalance_key: tuple[int, int] | None, freq: str, calendar: CalendarService) -> tuple[bool, tuple[int, int]]:
    if not calendar.is_open("cn", today):
        return False, prev_rebalance_key or (0, 0)
    if freq == "weekly":
        iso = today.isocalendar()
        key = (iso.year, iso.week)
    else:
        key = (today.year, today.month)
    return (prev_rebalance_key is None or key != prev_rebalance_key), key


def _pit_bar_series(snapshot: MarketDataSnapshot, iid: str, as_of: date) -> list:
    rows = [
        b
        for (k_iid, d), b in snapshot.bars.items()
        if k_iid == iid and d <= as_of and not b.suspended
    ]
    rows.sort(key=lambda b: b.trade_date)
    return rows


def run_etf_rotation_with_benchmark(
    snapshot: MarketDataSnapshot,
    run_cfg: RunConfig,
    rot_cfg: EtfRotationConfig,
    *,
    calendar: CalendarService | None = None,
) -> dict[str, Any]:
    """Run ETF rotation and compare against equal-weight Buy-and-Hold benchmark on the same pool."""
    cal = calendar or CalendarService()
    pool = list(rot_cfg.pool_instrument_ids) if rot_cfg.pool_instrument_ids else sorted(
        iid for iid, inst in snapshot.instruments.items() if inst.asset_class == AssetClass.ETF
    )
    if not pool:
        raise ValueError("ETF 轮动资产池为空")

    rebalance_log: list[dict[str, Any]] = []
    state = {"last_key": None, "seq": 0}

    def _on_eod(today: date, snap: MarketDataSnapshot, ledger: Ledger, cal_svc: CalendarService) -> list[Signal]:
        is_reb, new_key = _is_rebalance_day(today, state["last_key"], rot_cfg.rebalance_freq, cal_svc)
        if not is_reb:
            return []
        state["last_key"] = new_key

        # 1. PIT historical eligibility + momentum ranking
        min_bars_needed = max(rot_cfg.min_listing_days, rot_cfg.lookback_days + 1, rot_cfg.ma_trend_filter)
        candidates: list[tuple[Decimal, str, Decimal, Decimal | None]] = []
        excluded: list[dict[str, str]] = []

        for iid in pool:
            series = _pit_bar_series(snap, iid, today)
            if len(series) < min_bars_needed:
                excluded.append({"instrument_id": iid, "reason": f"listing_history<{min_bars_needed}"})
                continue
            avg_vol = sum((b.volume for b in series[-20:]), ZERO) / D(min(20, len(series)))
            if avg_vol < rot_cfg.min_avg_volume:
                excluded.append({"instrument_id": iid, "reason": "low_avg_volume"})
                continue

            cur_close = series[-1].close
            base_close = series[-(rot_cfg.lookback_days + 1)].close
            if base_close <= ZERO:
                continue
            mom = (cur_close / base_close) - ONE

            ma_val: Decimal | None = None
            if rot_cfg.ma_trend_filter > 0:
                ma_window = series[-rot_cfg.ma_trend_filter :]
                ma_val = sum((b.close for b in ma_window), ZERO) / D(len(ma_window))
                if cur_close < ma_val:
                    excluded.append({"instrument_id": iid, "reason": "below_ma_trend_filter"})
                    continue

            candidates.append((mom, iid, cur_close, ma_val))

        candidates.sort(key=lambda x: (-x[0], x[1]))
        selected = candidates[: max(1, rot_cfg.top_k)]
        slot_weight = ONE / D(max(1, rot_cfg.top_k))
        target_weights: dict[str, Decimal] = {iid: slot_weight for _, iid, _, _ in selected}
        cash_weight = ONE - sum(target_weights.values(), ZERO)

        # 2. Compute current equity & target deltas
        cur_prices: dict[str, Decimal] = {}
        mv = ZERO
        for iid in pool:
            px = snap.latest_bar_close(iid, today)
            if px is not None:
                cur_prices[iid] = px
                mv += q_money(ledger.total_shares(iid) * px)
        total_eq = mv + ledger.cash.total

        sig_time = datetime(today.year, today.month, today.day, 15, 0, tzinfo=CN_TZ)
        sells: list[Signal] = []
        buys: list[Signal] = []

        # Emit sells first (rot_0_sell_*) so next morning sells free up available cash before buys!
        for iid in pool:
            held_sh = ledger.total_shares(iid)
            px = cur_prices.get(iid)
            if held_sh <= ZERO or px is None:
                continue
            cur_val = q_money(held_sh * px)
            tgt_val = q_money(total_eq * target_weights.get(iid, ZERO))
            if tgt_val == ZERO:
                state["seq"] += 1
                sells.append(
                    Signal(
                        signal_id=f"rot_0_sell_{state['seq']:05d}",
                        instrument_id=iid,
                        side=OrderSide.SELL,
                        signal_time=sig_time,
                        target_shares=held_sh,
                        reason="etf_rotation_exit",
                    )
                )
            elif cur_val - tgt_val > q_money(total_eq * D("0.02")):
                excess_sh = ((cur_val - tgt_val) / px // D("100")) * D("100")
                if excess_sh >= D("100"):
                    state["seq"] += 1
                    sells.append(
                        Signal(
                            signal_id=f"rot_0_sell_{state['seq']:05d}",
                            instrument_id=iid,
                            side=OrderSide.SELL,
                            signal_time=sig_time,
                            target_shares=min(excess_sh, held_sh),
                            reason="etf_rotation_trim",
                        )
                    )

        for iid, w in sorted(target_weights.items()):
            px = cur_prices.get(iid)
            if px is None:
                continue
            held_val = q_money(ledger.total_shares(iid) * px)
            tgt_val = q_money(total_eq * w)
            deficit = tgt_val - held_val
            if deficit > q_money(total_eq * D("0.02")):
                state["seq"] += 1
                buys.append(
                    Signal(
                        signal_id=f"rot_1_buy_{state['seq']:05d}",
                        instrument_id=iid,
                        side=OrderSide.BUY,
                        signal_time=sig_time,
                        target_amount=deficit,
                        reason="etf_rotation_entry",
                    )
                )

        rebalance_log.append(
            {
                "date": today.isoformat(),
                "selected": [
                    {"instrument_id": iid, "momentum_pct": str((mom * D("100")).quantize(D("0.01"))), "weight": str(slot_weight)}
                    for mom, iid, _, _ in selected
                ],
                "cash_weight": str(cash_weight.quantize(D("0.01"))),
                "excluded": excluded,
            }
        )
        return sells + buys

    report = BacktestEngine(snapshot, run_cfg, calendar=cal).run([], on_eod_signals=_on_eod)

    # L2 Benchmark: equal-weight Buy-and-Hold on ETFs available at start_date
    start_eligible = [
        iid for iid in pool if snapshot.latest_bar_close(iid, run_cfg.start_date) is not None
    ]
    if not start_eligible:
        start_eligible = pool
    ew = ONE / D(len(start_eligible))
    bm_alloc = {iid: ew for iid in start_eligible}
    bm_plan = build_buy_and_hold_plan(
        snapshot, bm_alloc, run_cfg.start_date, run_cfg.end_date, run_cfg.initial_cash, calendar=cal
    )
    bm_cfg = RunConfig(
        run_name=f"{run_cfg.run_name}_bm_ew_bh",
        start_date=run_cfg.start_date,
        end_date=run_cfg.end_date,
        initial_cash=run_cfg.initial_cash,
        fill_price_mode=run_cfg.fill_price_mode,
        slippage_bps=run_cfg.slippage_bps,
        max_participation_rate=run_cfg.max_participation_rate,
        idle_cash_annual_rate=run_cfg.idle_cash_annual_rate,
        risk_free_annual_rate=run_cfg.risk_free_annual_rate,
        rule_overrides=run_cfg.rule_overrides,
        degradation_notes=run_cfg.degradation_notes,
    )
    bm_report = BacktestEngine(snapshot, bm_cfg, calendar=cal).run(bm_plan.signals)

    unfilled = [
        {
            "order_id": o.order_id,
            "instrument_id": o.instrument_id,
            "side": o.side.value,
            "scheduled_date": o.scheduled_date.isoformat(),
            "status": o.status.value,
            "filled_shares": str(o.filled_shares),
            "reject_reason": o.reject_reason,
        }
        for o in report.orders
        if o.status in (OrderStatus.REJECTED, OrderStatus.PARTIAL, OrderStatus.DEFERRED)
    ]

    excess_ret = round(
        float(report.metrics["total_return_pct"]) - float(bm_report.metrics["total_return_pct"]), 4
    )
    report.metrics["benchmark_name"] = f"等权买入持有 ({len(start_eligible)} 只初始可交易ETF)"
    report.metrics["benchmark_return_pct"] = bm_report.metrics["total_return_pct"]
    report.metrics["benchmark_max_drawdown_pct"] = bm_report.metrics["max_drawdown_pct"]
    report.metrics["excess_return_pct"] = excess_ret
    report.metrics["rebalance_count"] = len(rebalance_log)
    report.metrics["unfilled_or_partial_count"] = len(unfilled)
    report.metrics["benchmark_nav"] = [
        {"nav_date": n.nav_date.isoformat(), "unit_nav": str(n.unit_nav)}
        for n in bm_report.nav_actual
    ]

    return {
        "report": report,
        "benchmark_report": bm_report,
        "rebalance_log": rebalance_log,
        "unfilled_orders": unfilled,
        "verification_level": "L2",
    }
