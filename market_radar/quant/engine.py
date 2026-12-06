"""Deterministic event-driven backtest engine, dual-basis valuation, and XIRR metrics (V0.1a)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
import math
from typing import Any, Callable

from ..holidays import is_trading_day as _builtin_is_trading_day
from .executors import AShareExecutor, EtfExecutor, FundExecutor
from .ledger import Ledger
from .models import (
    AssetClass,
    CN_TZ,
    CashLedgerEntry,
    CorporateAction,
    D,
    DailyBar,
    ExternalCashFlow,
    Fill,
    FillPriceMode,
    FundApplication,
    FundNavRecord,
    Instrument,
    ONE,
    Order,
    OrderSide,
    OrderStatus,
    PortfolioNav,
    Signal,
    ValuationBasis,
    ZERO,
    q_money,
)
from .rules import RuleResolver, TradeRule


class CalendarService:
    """Multi-market trading/open calendar reusing Market Radar holiday schedules."""

    def __init__(self, extra_closed_dates: dict[str, set[date]] | None = None):
        self._extra_closed: dict[str, set[date]] = {
            k: set(v) for k, v in (extra_closed_dates or {}).items()
        }

    def is_open(self, calendar: str, d: date) -> bool:
        if d.weekday() >= 5:
            return False
        if d in self._extra_closed.get(calendar, set()):
            return False
        # Map custom calendar names (e.g., qdii_us -> cn & us)
        if calendar == "qdii_us":
            return _builtin_is_trading_day("cn", d) and _builtin_is_trading_day("us", d)
        if calendar == "qdii_hk":
            return _builtin_is_trading_day("cn", d) and _builtin_is_trading_day("hk", d)
        market = calendar if calendar in ("cn", "fund", "hk", "us") else "cn"
        return _builtin_is_trading_day(market, d)

    def next_open_day(self, calendar: str, d: date) -> date:
        cur = d + timedelta(days=1)
        for _ in range(30):
            if self.is_open(calendar, cur):
                return cur
            cur += timedelta(days=1)
        raise RuntimeError(f"No open day found within 30 days after {d.isoformat()} for {calendar}")

    def add_open_days(self, calendar: str, d: date, n: int) -> date:
        cur = d
        for _ in range(max(0, n)):
            cur = self.next_open_day(calendar, cur)
        return cur


@dataclass(frozen=True)
class MarketDataSnapshot:
    """Immutable data snapshot for deterministic replay."""

    snapshot_id: str
    instruments: dict[str, Instrument]
    bars: dict[tuple[str, date], DailyBar] = field(default_factory=dict)
    fund_navs: dict[tuple[str, date], FundNavRecord] = field(default_factory=dict)
    corporate_actions: tuple[CorporateAction, ...] = ()
    data_nature: str = "synthetic"

    def get_bar(self, instrument_id: str, d: date) -> DailyBar | None:
        return self.bars.get((instrument_id, d))

    def get_fund_nav(self, instrument_id: str, d: date) -> FundNavRecord | None:
        return self.fund_navs.get((instrument_id, d))

    def latest_bar_close(self, instrument_id: str, as_of: date) -> Decimal | None:
        candidates = [
            (d, b.close)
            for (iid, d), b in self.bars.items()
            if iid == instrument_id and d <= as_of
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        return candidates[-1][1]

    def latest_disclosed_nav(self, instrument_id: str, as_of_dt: datetime) -> Decimal | None:
        """PIT valuation: latest NAV whose ``available_at <= as_of_dt``."""
        candidates = [
            (d, rec.nav)
            for (iid, d), rec in self.fund_navs.items()
            if iid == instrument_id and d <= as_of_dt.date() and rec.available_at <= as_of_dt
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        return candidates[-1][1]

    def settled_actual_nav(self, instrument_id: str, as_of: date) -> Decimal | None:
        """Ex-post attribution valuation: latest NAV with ``nav_date <= as_of``."""
        candidates = [
            (d, rec.nav)
            for (iid, d), rec in self.fund_navs.items()
            if iid == instrument_id and d <= as_of
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        return candidates[-1][1]


@dataclass(frozen=True)
class RunConfig:
    run_name: str
    start_date: date
    end_date: date
    initial_cash: Decimal
    fill_price_mode: FillPriceMode = FillPriceMode.NEXT_OPEN
    slippage_bps: Decimal = ZERO
    max_participation_rate: Decimal = D("0.05")
    rights_policy: str = "waive"
    idle_cash_annual_rate: Decimal = ZERO
    risk_free_annual_rate: Decimal = D("0.02")
    engine_version: str = "0.2.0"
    rule_overrides: dict[str, Any] = field(default_factory=dict)
    degradation_notes: tuple[str, ...] = ()

    def frozen_hash(self) -> str:
        payload = json.dumps(
            {
                "run_name": self.run_name,
                "start_date": self.start_date.isoformat(),
                "end_date": self.end_date.isoformat(),
                "initial_cash": str(self.initial_cash),
                "fill_price_mode": self.fill_price_mode.value,
                "slippage_bps": str(self.slippage_bps),
                "max_participation_rate": str(self.max_participation_rate),
                "rights_policy": self.rights_policy,
                "idle_cash_annual_rate": str(self.idle_cash_annual_rate),
                "risk_free_annual_rate": str(self.risk_free_annual_rate),
                "engine_version": self.engine_version,
                "rule_overrides": {k: str(v) for k, v in sorted(self.rule_overrides.items())},
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass
class RunReport:
    run_id: str
    snapshot_id: str
    data_nature: str
    engine_version: str
    frozen_config_hash: str
    resolved_rule_versions: tuple[str, ...]
    degradation_notes: tuple[str, ...]
    orders: list[Order]
    fills: list[Fill]
    fund_applications: list[FundApplication]
    cash_entries: list[CashLedgerEntry]
    nav_decision: list[PortfolioNav]
    nav_actual: list[PortfolioNav]
    metrics: dict[str, Any]

    def fingerprint(self) -> str:
        """Deterministic SHA-256 over all orders, fills, fund apps, cash ledger, and NAV curves."""
        payload = {
            "snapshot_id": self.snapshot_id,
            "frozen_config_hash": self.frozen_config_hash,
            "engine_version": self.engine_version,
            "resolved_rule_versions": list(self.resolved_rule_versions),
            "orders": [
                (o.order_id, o.instrument_id, o.side.value, o.status.value, str(o.filled_shares), o.reject_reason, o.rule_version)
                for o in self.orders
            ],
            "fills": [
                (f.fill_id, f.order_id, f.trade_date.isoformat(), str(f.price), str(f.shares), str(f.total_fee), str(f.net_cash_delta))
                for f in self.fills
            ],
            "fund_apps": [
                (a.app_id, a.order_id, a.status.value, a.effective_nav_date.isoformat(), str(a.confirmed_shares), str(a.fee), str(a.net_amount))
                for a in self.fund_applications
            ],
            "cash": [
                (c.entry_id, c.event_key, str(c.balance_after.available), str(c.balance_after.withdrawable), str(c.balance_after.frozen), str(c.balance_after.in_transit))
                for c in self.cash_entries
            ],
            "nav_decision": [
                (n.nav_date.isoformat(), str(n.total_equity), str(n.unit_nav))
                for n in self.nav_decision
            ],
            "nav_actual": [
                (n.nav_date.isoformat(), str(n.total_equity), str(n.unit_nav))
                for n in self.nav_actual
            ],
        }
        raw = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_xirr(cash_flows: list[tuple[date, Decimal]]) -> float | None:
    """Compute annualized XIRR (%) using bisection on investor-perspective cash flows.

    Investor deposits are negative; ending portfolio value / withdrawals are positive.
    """
    if len(cash_flows) < 2:
        return None
    flows = sorted([(d, float(a)) for d, a in cash_flows], key=lambda x: x[0])
    if not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    d0 = flows[0][0]
    if all(d == d0 for d, _ in flows):
        return None

    def npv(rate: float) -> float:
        return sum(a / ((1.0 + rate) ** ((d - d0).days / 365.0)) for d, a in flows)

    lo, hi = -0.9999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2.0
        f_mid = npv(mid)
        if abs(f_mid) < 1e-8 or (hi - lo) < 1e-9:
            return round(mid * 100.0, 4)
        if f_lo * f_mid <= 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return round(((lo + hi) / 2.0) * 100.0, 4)


def _max_drawdown_stats(navs: list[PortfolioNav]) -> tuple[float, int | None]:
    """Return ``(max_drawdown_pct, max_drawdown_recovery_days)``."""
    peak = ZERO
    mdd = ZERO
    trough_idx: int | None = None
    peak_at_mdd = ZERO
    for i, n in enumerate(navs):
        if n.unit_nav > peak:
            peak = n.unit_nav
        if peak > ZERO:
            dd = (n.unit_nav / peak - ONE) * D("100")
            if dd < mdd:
                mdd = dd
                trough_idx = i
                peak_at_mdd = peak

    recovery_days: int | None = None
    if trough_idx is not None and mdd < ZERO:
        trough_date = navs[trough_idx].nav_date
        for n in navs[trough_idx + 1 :]:
            if n.unit_nav >= peak_at_mdd:
                recovery_days = (n.nav_date - trough_date).days
                break
    elif navs:
        recovery_days = 0
    return round(float(mdd), 4), recovery_days


def _compute_risk_and_activity_metrics(
    navs: list[PortfolioNav],
    fills: list[Fill],
    fund_apps: list[FundApplication],
    start_date: date,
    end_date: date,
    risk_free_annual: Decimal,
) -> dict[str, Any]:
    mdd_pct, recovery_days = _max_drawdown_stats(navs)

    # CAGR (time-weighted, requires >= 30 calendar days)
    cal_days = max(1, (end_date - start_date).days)
    cagr_pct: float | None = None
    if navs and cal_days >= 30 and navs[-1].unit_nav > ZERO:
        end_nav = float(navs[-1].unit_nav)
        cagr_pct = round(((end_nav ** (365.0 / cal_days)) - 1.0) * 100.0, 4)

    # Weekday daily returns for volatility / Sharpe / Sortino
    wk_navs = [n for n in navs if n.nav_date.weekday() < 5]
    daily_rets: list[float] = []
    for i in range(1, len(wk_navs)):
        prev_v = float(wk_navs[i - 1].unit_nav)
        cur_v = float(wk_navs[i].unit_nav)
        if prev_v > 0:
            daily_rets.append(cur_v / prev_v - 1.0)

    ann_vol_pct: float | None = None
    sharpe: float | None = None
    sortino: float | None = None
    rf_daily = float(risk_free_annual) / 252.0

    if len(daily_rets) >= 2:
        mean_r = sum(daily_rets) / len(daily_rets)
        var = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std = math.sqrt(var)
        ann_vol_pct = round(std * math.sqrt(252.0) * 100.0, 4)
        if std > 1e-12:
            sharpe = round(((mean_r - rf_daily) / std) * math.sqrt(252.0), 4)
        downside = [min(0.0, r - rf_daily) ** 2 for r in daily_rets]
        down_std = math.sqrt(sum(downside) / len(downside))
        if down_std > 1e-12:
            sortino = round(((mean_r - rf_daily) / down_std) * math.sqrt(252.0), 4)

    calmar: float | None = None
    if cagr_pct is not None and mdd_pct < 0:
        calmar = round(cagr_pct / abs(mdd_pct), 4)

    # Capital utilization & turnover
    util_vals = [
        float(n.market_value / n.total_equity) * 100.0
        for n in wk_navs
        if n.total_equity > ZERO
    ]
    cap_util = round(sum(util_vals) / len(util_vals), 2) if util_vals else 0.0

    avg_eq = (
        sum((float(n.total_equity) for n in wk_navs), 0.0) / len(wk_navs)
        if wk_navs
        else 0.0
    )
    traded_notional = float(
        sum((f.gross_amount for f in fills), ZERO) + sum((a.gross_amount for a in fund_apps), ZERO)
    )
    turnover_pct = round((traded_notional / avg_eq) * 100.0, 2) if avg_eq > 0 else 0.0

    return {
        "cagr_pct": cagr_pct,
        "max_drawdown_pct": mdd_pct,
        "max_drawdown_recovery_days": recovery_days,
        "annual_volatility_pct": ann_vol_pct,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "turnover_pct": turnover_pct,
        "capital_utilization_pct": cap_util,
    }


class BacktestEngine:
    """Deterministic event-driven backtest engine for A-shares, ETFs, and mutual funds."""

    def __init__(
        self,
        snapshot: MarketDataSnapshot,
        config: RunConfig,
        *,
        rules: list[TradeRule] | None = None,
        calendar: CalendarService | None = None,
    ):
        self.snapshot = snapshot
        self.config = config
        self.calendar = calendar or CalendarService()
        self.resolver = RuleResolver(rules=rules, overrides=config.rule_overrides)
        self.a_share_exec = AShareExecutor(
            self.resolver,
            self.calendar.next_open_day,
            fill_price_mode=config.fill_price_mode,
            slippage_bps=config.slippage_bps,
            max_participation_rate=config.max_participation_rate,
        )
        self.etf_exec = EtfExecutor(
            self.resolver,
            self.calendar.next_open_day,
            fill_price_mode=config.fill_price_mode,
            slippage_bps=config.slippage_bps,
            max_participation_rate=config.max_participation_rate,
        )
        self.fund_exec = FundExecutor(
            self.resolver,
            self.calendar.is_open,
            self.calendar.next_open_day,
            self.calendar.add_open_days,
        )

    def run(
        self,
        signals: list[Signal],
        external_cash_flows: list[ExternalCashFlow] | None = None,
        *,
        on_eod_signals: Callable[[date, MarketDataSnapshot, Ledger, CalendarService], list[Signal]] | None = None,
    ) -> RunReport:
        start_dt = datetime(
            self.config.start_date.year,
            self.config.start_date.month,
            self.config.start_date.day,
            9,
            0,
            tzinfo=CN_TZ,
        )
        ledger = Ledger(self.config.initial_cash, start_dt)

        # Group inputs deterministically by date
        sig_by_date: dict[date, list[Signal]] = {}
        for s in sorted(signals, key=lambda x: (x.signal_time, x.signal_id)):
            sig_by_date.setdefault(s.signal_time.date(), []).append(s)

        cf_by_date: dict[date, list[ExternalCashFlow]] = {}
        for cf in sorted(external_cash_flows or [], key=lambda x: (x.flow_date, x.flow_id)):
            cf_by_date.setdefault(cf.flow_date, []).append(cf)

        ca_by_date: dict[date, list[CorporateAction]] = {}
        for ca in sorted(self.snapshot.corporate_actions, key=lambda x: (x.ex_date, x.action_id)):
            ca_by_date.setdefault(ca.ex_date, []).append(ca)

        orders: list[Order] = []
        order_lookup: dict[str, Order] = {}
        order_seq = 0

        def _new_order(sig: Signal, sched_date: date) -> Order:
            nonlocal order_seq
            order_seq += 1
            o = Order(
                order_id=f"ord_{order_seq:06d}",
                signal_id=sig.signal_id,
                instrument_id=sig.instrument_id,
                side=sig.side,
                created_at=sig.signal_time,
                scheduled_date=sched_date,
                requested_shares=sig.target_shares,
                requested_amount=sig.target_amount,
                defer_on_block=sig.defer_on_block,
            )
            orders.append(o)
            order_lookup[o.order_id] = o
            return o

        nav_decision: list[PortfolioNav] = []
        nav_actual: list[PortfolioNav] = []

        # Time-weighted unit-NAV share tracking
        shares_outstanding = q_money(self.config.initial_cash)
        last_unit_nav_decision = ONE
        last_unit_nav_actual = ONE
        xirr_flows: list[tuple[date, Decimal]] = [(self.config.start_date, -q_money(self.config.initial_cash))]

        def _execute_exchange_order(o: Order, exec_dt: datetime) -> None:
            inst = self.snapshot.instruments[o.instrument_id]
            bar = self.snapshot.get_bar(o.instrument_id, o.scheduled_date)
            executor = self.a_share_exec if inst.asset_class == AssetClass.A_SHARE else self.etf_exec
            executor.execute(o, inst, bar, ledger, exec_dt)
            if o.status == OrderStatus.DEFERRED:
                o.scheduled_date = self.calendar.next_open_day(inst.calendar, o.scheduled_date)

        cur = self.config.start_date
        while cur <= self.config.end_date:
            morning_dt = datetime(cur.year, cur.month, cur.day, 9, 25, tzinfo=CN_TZ)
            open_dt = datetime(cur.year, cur.month, cur.day, 9, 30, tzinfo=CN_TZ)
            eod_dt = datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ)
            post_dt = datetime(cur.year, cur.month, cur.day, 16, 0, tzinfo=CN_TZ)

            # 1. Morning: unlock T+1 withdrawable cash
            ledger.unlock_withdrawable(cur, morning_dt)

            # 2. External cash flows
            for cf in cf_by_date.get(cur, []):
                ledger.apply_external_cash_flow(cf, morning_dt)
                if last_unit_nav_actual > ZERO:
                    shares_outstanding += cf.amount / last_unit_nav_actual
                xirr_flows.append((cur, -cf.amount))

            # 3. Corporate actions
            for ca in ca_by_date.get(cur, []):
                inst = self.snapshot.instruments[ca.instrument_id]
                ledger.apply_corporate_action(
                    ca,
                    inst,
                    morning_dt,
                    rights_policy=self.config.rights_policy,
                )

            # 4. Morning fund confirmations & settlements
            self.fund_exec.process_day(
                cur,
                morning_dt,
                self.snapshot.instruments,
                self.snapshot.get_fund_nav,
                order_lookup,
                ledger,
            )

            # 5. Execute scheduled/deferred orders due today
            for o in list(orders):
                if o.status not in (OrderStatus.PENDING, OrderStatus.DEFERRED) or o.scheduled_date != cur:
                    continue
                inst = self.snapshot.instruments[o.instrument_id]
                if inst.asset_class in (AssetClass.A_SHARE, AssetClass.ETF):
                    _execute_exchange_order(o, open_dt)
                elif inst.asset_class == AssetClass.MUTUAL_FUND:
                    o.status = OrderStatus.PENDING
                    o.created_at = open_dt
                    self.fund_exec.submit(o, inst, ledger)
                    if o.status == OrderStatus.DEFERRED:
                        o.scheduled_date = self.calendar.next_open_day(inst.calendar, cur)

            # 6. Process signals emitted today (static + optional dynamic PIT EOD callback)
            todays_signals = list(sig_by_date.get(cur, []))
            if on_eod_signals is not None:
                dyn = on_eod_signals(cur, self.snapshot, ledger, self.calendar)
                if dyn:
                    todays_signals.extend(sorted(dyn, key=lambda x: (x.signal_time, x.signal_id)))

            for sig in todays_signals:
                inst = self.snapshot.instruments[sig.instrument_id]
                if inst.asset_class in (AssetClass.A_SHARE, AssetClass.ETF):
                    # Signals before 15:00 execute intraday today (e.g. T+0 round-trip);
                    # EOD signals (>= 15:00) execute on next trading day (no look-ahead).
                    if (sig.signal_time.hour, sig.signal_time.minute) < (15, 0):
                        o = _new_order(sig, cur)
                        _execute_exchange_order(o, sig.signal_time)
                    else:
                        next_d = self.calendar.next_open_day(inst.calendar, cur)
                        _new_order(sig, next_d)
                elif inst.asset_class == AssetClass.MUTUAL_FUND:
                    o = _new_order(sig, cur)
                    self.fund_exec.submit(o, inst, ledger)
                    if o.status == OrderStatus.DEFERRED:
                        o.scheduled_date = self.calendar.next_open_day(inst.calendar, cur)

            # 7. Post-close fund confirmations & settlements + optional idle cash interest
            self.fund_exec.process_day(
                cur,
                post_dt,
                self.snapshot.instruments,
                self.snapshot.get_fund_nav,
                order_lookup,
                ledger,
            )
            if self.config.idle_cash_annual_rate > ZERO:
                ledger.accrue_idle_cash_interest(cur, self.config.idle_cash_annual_rate, post_dt)

            # 8. Dual-basis EOD valuation & ledger reconciliation
            def _price_decision(iid: str) -> Decimal | None:
                inst = self.snapshot.instruments[iid]
                if inst.asset_class == AssetClass.MUTUAL_FUND:
                    return self.snapshot.latest_disclosed_nav(iid, eod_dt)
                return self.snapshot.latest_bar_close(iid, cur)

            def _price_actual(iid: str) -> Decimal | None:
                inst = self.snapshot.instruments[iid]
                if inst.asset_class == AssetClass.MUTUAL_FUND:
                    return self.snapshot.settled_actual_nav(iid, cur)
                return self.snapshot.latest_bar_close(iid, cur)

            mv_dec, eq_dec, miss_dec = ledger.reconcile_eod(cur, _price_decision)
            mv_act, eq_act, miss_act = ledger.reconcile_eod(cur, _price_actual)

            unit_dec = (eq_dec / shares_outstanding) if shares_outstanding > ZERO else ONE
            unit_act = (eq_act / shares_outstanding) if shares_outstanding > ZERO else ONE
            last_unit_nav_decision = unit_dec
            last_unit_nav_actual = unit_act

            nav_decision.append(
                PortfolioNav(
                    nav_date=cur,
                    valuation_basis=ValuationBasis.AS_OF_DECISION,
                    market_value=mv_dec,
                    cash_total=ledger.cash.total,
                    total_equity=eq_dec,
                    unit_nav=unit_dec.quantize(Decimal("0.000001")),
                    shares_outstanding=shares_outstanding,
                    missing_valuations=miss_dec,
                )
            )
            nav_actual.append(
                PortfolioNav(
                    nav_date=cur,
                    valuation_basis=ValuationBasis.SETTLED_ACTUAL,
                    market_value=mv_act,
                    cash_total=ledger.cash.total,
                    total_equity=eq_act,
                    unit_nav=unit_act.quantize(Decimal("0.000001")),
                    shares_outstanding=shares_outstanding,
                    missing_valuations=miss_act,
                )
            )

            cur += timedelta(days=1)

        # Finalize metrics
        ending_eq = nav_actual[-1].total_equity if nav_actual else self.config.initial_cash
        xirr_flows.append((self.config.end_date, ending_eq))
        tw_ret = (
            float((nav_actual[-1].unit_nav - ONE) * D("100"))
            if nav_actual
            else 0.0
        )
        total_fees = sum((f.total_fee for f in ledger.fills), ZERO) + sum(
            (a.fee for a in self.fund_exec.applications), ZERO
        )
        rule_versions = tuple(sorted({o.rule_version for o in orders if o.rule_version}))
        cfg_hash = self.config.frozen_hash()
        risk_metrics = _compute_risk_and_activity_metrics(
            nav_actual,
            ledger.fills,
            self.fund_exec.applications,
            self.config.start_date,
            self.config.end_date,
            self.config.risk_free_annual_rate,
        )

        report = RunReport(
            run_id=f"run_{cfg_hash}_{self.snapshot.snapshot_id}",
            snapshot_id=self.snapshot.snapshot_id,
            data_nature=self.snapshot.data_nature,
            engine_version=self.config.engine_version,
            frozen_config_hash=cfg_hash,
            resolved_rule_versions=rule_versions,
            degradation_notes=self.config.degradation_notes,
            orders=orders,
            fills=ledger.fills,
            fund_applications=self.fund_exec.applications,
            cash_entries=ledger.cash_entries,
            nav_decision=nav_decision,
            nav_actual=nav_actual,
            metrics={
                "total_return_pct": round(tw_ret, 4),
                **risk_metrics,
                "xirr_pct": compute_xirr(xirr_flows),
                "ending_equity": str(ending_eq),
                "total_fees": str(total_fees),
                "idle_cash_interest": str(ledger.total_idle_interest),
                "fill_count": len(ledger.fills),
                "fund_app_count": len(self.fund_exec.applications),
                "rejected_order_count": sum(1 for o in orders if o.status == OrderStatus.REJECTED),
                "deferred_order_count": sum(1 for o in orders if o.status == OrderStatus.DEFERRED),
            },
        )
        return report
