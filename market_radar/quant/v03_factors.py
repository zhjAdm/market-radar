"""V0.3 A-share Factor Laboratory (PIT fundamentals, revisions, historical constituents, Rank IC) & Multi-Factor Selection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import math
from typing import Any

from .engine import BacktestEngine, CalendarService, MarketDataSnapshot, RunConfig
from .ledger import Ledger
from .models import (
    AssetClass,
    Board,
    CN_TZ,
    D,
    DailyBar,
    Instrument,
    InstrumentStatus,
    ONE,
    OrderSide,
    Signal,
    ZERO,
    q_money,
)
from .strategies_v01 import build_buy_and_hold_plan


@dataclass(frozen=True)
class FundamentalRecord:
    instrument_id: str
    report_period: str  # e.g. "2025Q3", "2025Q4", "2026Q1"
    available_at: datetime  # exact announcement timestamp (strict PIT)
    revision: int = 1  # 1 = initial disclosure, 2+ = restated/revised
    pe_ttm: Decimal | None = None
    pb: Decimal | None = None
    roe: Decimal | None = None  # % e.g. 15.2
    revenue_yoy: Decimal | None = None  # % e.g. 12.5
    debt_to_asset: Decimal | None = None  # % e.g. 45.0
    dividend_yield: Decimal | None = None  # % e.g. 3.2
    market_cap: Decimal | None = None  # RMB (e.g. 1e10)
    industry: str = "综合"


@dataclass(frozen=True)
class IndexMemberRecord:
    index_id: str
    instrument_id: str
    effective_from: date
    effective_to: date | None = None


@dataclass(frozen=True)
class FactorDefinition:
    key: str
    name: str
    family: str
    direction: int  # +1 higher is better, -1 lower is better
    warmup_days: int
    data_dependency: str
    formula: str


FACTOR_REGISTRY: dict[str, FactorDefinition] = {
    "value_ep": FactorDefinition("value_ep", "盈利收益率 (EP)", "value", 1, 1, "fundamental", "1 / PE_TTM"),
    "value_bp": FactorDefinition("value_bp", "账面市值比 (BP)", "value", 1, 1, "fundamental", "1 / PB"),
    "quality_roe": FactorDefinition("quality_roe", "净资产收益率 (ROE)", "quality", 1, 1, "fundamental", "ROE (%)"),
    "growth_rev": FactorDefinition("growth_rev", "营收同比增速", "growth", 1, 1, "fundamental", "Revenue YoY (%)"),
    "momentum_20d": FactorDefinition("momentum_20d", "20日动量", "momentum", 1, 21, "bar", "Close_t / Close_{t-20} - 1"),
    "reversal_5d": FactorDefinition("reversal_5d", "5日短期反转", "reversal", 1, 6, "bar", "-(Close_t / Close_{t-5} - 1)"),
    "low_vol_20d": FactorDefinition("low_vol_20d", "20日低波动", "low_vol", 1, 21, "bar", "-Std(DailyRet_20d)"),
    "size_small": FactorDefinition("size_small", "小市值因子", "size", 1, 1, "fundamental", "-ln(MarketCap)"),
}


def pit_fundamental(
    records: list[FundamentalRecord],
    instrument_id: str,
    as_of_dt: datetime,
) -> FundamentalRecord | None:
    """Strict PIT fundamental lookup: only records with ``available_at <= as_of_dt``.

    Selects the latest ``report_period``, and within the same period the highest ``revision``.
    """
    elig = [
        r
        for r in records
        if r.instrument_id == instrument_id and r.available_at <= as_of_dt
    ]
    if not elig:
        return None
    elig.sort(key=lambda r: (r.report_period, r.revision, r.available_at))
    return elig[-1]


def pit_index_members(
    members: list[IndexMemberRecord],
    index_id: str,
    as_of: date,
) -> set[str]:
    """Return active index constituents on ``as_of`` (no survivorship look-ahead)."""
    return {
        m.instrument_id
        for m in members
        if m.index_id == index_id
        and m.effective_from <= as_of
        and (m.effective_to is None or as_of <= m.effective_to)
    }


# --- Cross-sectional processing ---


def winsorize_mad(values: dict[str, float], k: float = 3.0) -> dict[str, float]:
    """MAD-based cross-sectional winsorization."""
    if len(values) < 3:
        return dict(values)
    sorted_v = sorted(values.values())
    n = len(sorted_v)
    med = sorted_v[n // 2] if n % 2 == 1 else 0.5 * (sorted_v[n // 2 - 1] + sorted_v[n // 2])
    abs_devs = sorted(abs(v - med) for v in sorted_v)
    mad = abs_devs[n // 2] if n % 2 == 1 else 0.5 * (abs_devs[n // 2 - 1] + abs_devs[n // 2])
    if mad < 1e-12:
        return dict(values)
    scaled = 1.4826 * mad * k
    lo, hi = med - scaled, med + scaled
    return {iid: min(hi, max(lo, v)) for iid, v in values.items()}


def zscore_standardize(values: dict[str, float]) -> dict[str, float]:
    if len(values) < 2:
        return {iid: 0.0 for iid in values}
    mean = sum(values.values()) / len(values)
    var = sum((v - mean) ** 2 for v in values.values()) / len(values)
    std = math.sqrt(var)
    if std < 1e-12:
        return {iid: 0.0 for iid in values}
    return {iid: (v - mean) / std for iid, v in values.items()}


def neutralize_industry_and_size(
    values: dict[str, float],
    industries: dict[str, str],
    log_mcaps: dict[str, float],
) -> dict[str, float]:
    """Demean within industry, then orthogonalize against log market cap via 1D OLS."""
    # 1. Industry demean
    by_ind: dict[str, list[str]] = {}
    for iid in values:
        by_ind.setdefault(industries.get(iid, "综合"), []).append(iid)
    demeaned: dict[str, float] = {}
    for ind, iids in by_ind.items():
        if len(iids) >= 2:
            m = sum(values[i] for i in iids) / len(iids)
            for i in iids:
                demeaned[i] = values[i] - m
        else:
            for i in iids:
                demeaned[i] = values[i]

    # 2. Size residualization (OLS against log_mcap)
    common = [i for i in demeaned if i in log_mcaps]
    if len(common) < 3:
        return demeaned
    mx = sum(log_mcaps[i] for i in common) / len(common)
    my = sum(demeaned[i] for i in common) / len(common)
    sxx = sum((log_mcaps[i] - mx) ** 2 for i in common)
    if sxx < 1e-12:
        return demeaned
    sxy = sum((log_mcaps[i] - mx) * (demeaned[i] - my) for i in common)
    beta = sxy / sxx
    alpha = my - beta * mx
    out = dict(demeaned)
    for i in common:
        out[i] = demeaned[i] - (alpha + beta * log_mcaps[i])
    return out


def _ranks(vals: list[float]) -> list[float]:
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    out = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            out[order[k]] = avg_rank
        i = j + 1
    return out


def spearman_rank_ic(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if dx < 1e-12 or dy < 1e-12:
        return None
    return num / (dx * dy)


# --- PIT Factor Extraction ---


def _pit_bars(snapshot: MarketDataSnapshot, iid: str, as_of: date) -> list[DailyBar]:
    rows = [
        b
        for (k_iid, d), b in snapshot.bars.items()
        if k_iid == iid and d <= as_of and not b.suspended
    ]
    rows.sort(key=lambda b: b.trade_date)
    return rows


def compute_raw_factor_cross_section(
    factor_key: str,
    universe_ids: list[str],
    as_of: date,
    snapshot: MarketDataSnapshot,
    fundamentals: list[FundamentalRecord],
) -> dict[str, float]:
    if factor_key not in FACTOR_REGISTRY:
        raise ValueError(f"Unknown factor: {factor_key}")
    as_of_dt = datetime(as_of.year, as_of.month, as_of.day, 15, 0, tzinfo=CN_TZ)
    raw: dict[str, float] = {}

    for iid in universe_ids:
        inst = snapshot.instruments.get(iid)
        if inst is None or inst.asset_class != AssetClass.A_SHARE:
            continue
        if inst.status_on(as_of) in (InstrumentStatus.ST, InstrumentStatus.DELISTING, InstrumentStatus.SUSPENDED):
            continue

        if factor_key in ("value_ep", "value_bp", "quality_roe", "growth_rev", "size_small"):
            f = pit_fundamental(fundamentals, iid, as_of_dt)
            if f is None:
                continue
            if factor_key == "value_ep" and f.pe_ttm is not None and f.pe_ttm > ZERO:
                raw[iid] = float(ONE / f.pe_ttm)
            elif factor_key == "value_bp" and f.pb is not None and f.pb > ZERO:
                raw[iid] = float(ONE / f.pb)
            elif factor_key == "quality_roe" and f.roe is not None:
                raw[iid] = float(f.roe)
            elif factor_key == "growth_rev" and f.revenue_yoy is not None:
                raw[iid] = float(f.revenue_yoy)
            elif factor_key == "size_small" and f.market_cap is not None and f.market_cap > ZERO:
                raw[iid] = -math.log(float(f.market_cap))
        else:
            bars = _pit_bars(snapshot, iid, as_of)
            if factor_key == "momentum_20d" and len(bars) >= 21:
                raw[iid] = float(bars[-1].close / bars[-21].close - ONE)
            elif factor_key == "reversal_5d" and len(bars) >= 6:
                raw[iid] = -float(bars[-1].close / bars[-6].close - ONE)
            elif factor_key == "low_vol_20d" and len(bars) >= 21:
                rets = [float(bars[i].close / bars[i - 1].close - ONE) for i in range(len(bars) - 20, len(bars))]
                m = sum(rets) / len(rets)
                std = math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets))
                raw[iid] = -std

    return raw


def process_cross_section(
    raw: dict[str, float],
    as_of: date,
    fundamentals: list[FundamentalRecord],
    *,
    neutralize: bool = True,
) -> dict[str, float]:
    if not raw:
        return {}
    clean = winsorize_mad(raw)
    if neutralize:
        as_of_dt = datetime(as_of.year, as_of.month, as_of.day, 15, 0, tzinfo=CN_TZ)
        industries: dict[str, str] = {}
        log_mcaps: dict[str, float] = {}
        for iid in clean:
            f = pit_fundamental(fundamentals, iid, as_of_dt)
            if f is not None:
                industries[iid] = f.industry
                if f.market_cap is not None and f.market_cap > ZERO:
                    log_mcaps[iid] = math.log(float(f.market_cap))
        clean = neutralize_industry_and_size(clean, industries, log_mcaps)
    return zscore_standardize(clean)


def evaluate_factor_lab(
    factor_key: str,
    snapshot: MarketDataSnapshot,
    fundamentals: list[FundamentalRecord],
    index_members: list[IndexMemberRecord],
    *,
    index_id: str = "INDEX:CSI_SAMPLE",
    start_date: date = date(2025, 11, 3),
    end_date: date = date(2026, 6, 30),
    forward_days: int = 10,
    quantiles: int = 5,
    neutralize: bool = True,
) -> dict[str, Any]:
    """Run PIT single-factor evaluation: coverage, Rank IC, ICIR, and Q1..Qn quantile returns."""
    fdef = FACTOR_REGISTRY[factor_key]
    all_dates = sorted({d for (_, d) in snapshot.bars.keys() if start_date <= d <= end_date})
    # Non-overlapping evaluation dates spaced by forward_days
    eval_dates = all_dates[:: max(1, forward_days)]

    ic_series: list[dict[str, Any]] = []
    cov_list: list[float] = []
    q_buckets: dict[int, list[float]] = {q: [] for q in range(1, quantiles + 1)}

    for idx_pos, d in enumerate(eval_dates):
        pos = all_dates.index(d)
        if pos + 1 + forward_days >= len(all_dates):
            break
        entry_d = all_dates[pos + 1]
        exit_d = all_dates[pos + 1 + forward_days]

        members = sorted(pit_index_members(index_members, index_id, d))
        if not members:
            continue
        raw = compute_raw_factor_cross_section(factor_key, members, d, snapshot, fundamentals)
        cov_list.append(len(raw) / len(members) * 100.0)
        proc = process_cross_section(raw, d, fundamentals, neutralize=neutralize)

        xs: list[float] = []
        ys: list[float] = []
        pairs: list[tuple[float, float]] = []
        for iid, score in sorted(proc.items()):
            b_in = snapshot.get_bar(iid, entry_d)
            b_out = snapshot.get_bar(iid, exit_d)
            if b_in is None or b_out is None or b_in.suspended or b_in.open <= ZERO:
                continue
            fwd_ret = float(b_out.close / b_in.open - ONE) * 100.0
            xs.append(score)
            ys.append(fwd_ret)
            pairs.append((score, fwd_ret))

        ic = spearman_rank_ic(xs, ys)
        if ic is not None:
            ic_series.append({"date": d.isoformat(), "rank_ic": round(ic, 4), "sample_size": len(xs)})

        if len(pairs) >= quantiles:
            pairs.sort(key=lambda x: x[0])
            n = len(pairs)
            for q in range(quantiles):
                lo = int(q * n / quantiles)
                hi = int((q + 1) * n / quantiles)
                chunk = [r for _, r in pairs[lo:hi]]
                if chunk:
                    q_buckets[q + 1].append(sum(chunk) / len(chunk))

    ics = [x["rank_ic"] for x in ic_series]
    mean_ic = round(sum(ics) / len(ics), 4) if ics else None
    ic_std = (
        math.sqrt(sum((x - mean_ic) ** 2 for x in ics) / (len(ics) - 1))
        if len(ics) >= 2 and mean_ic is not None
        else None
    )
    icir = round(mean_ic / ic_std, 4) if mean_ic is not None and ic_std and ic_std > 1e-12 else None

    q_summary = {
        f"Q{q}": round(sum(vals) / len(vals), 4) if vals else None
        for q, vals in q_buckets.items()
    }
    top_q = q_summary.get(f"Q{quantiles}")
    bot_q = q_summary.get("Q1")
    ls_spread = round(top_q - bot_q, 4) if top_q is not None and bot_q is not None else None

    return {
        "factor": {
            "key": fdef.key,
            "name": fdef.name,
            "family": fdef.family,
            "formula": fdef.formula,
            "data_dependency": fdef.data_dependency,
        },
        "index_id": index_id,
        "neutralized": neutralize,
        "forward_days": forward_days,
        "periods_evaluated": len(ic_series),
        "avg_coverage_pct": round(sum(cov_list) / len(cov_list), 2) if cov_list else 0.0,
        "mean_rank_ic": mean_ic,
        "icir": icir,
        "quantile_returns_pct": q_summary,
        "long_short_spread_pct": ls_spread,
        "ic_series": ic_series,
    }


# --- Multi-Factor Stock Selection Backtest ---


@dataclass(frozen=True)
class MultiFactorConfig:
    factor_weights: dict[str, float]
    index_id: str = "INDEX:CSI_SAMPLE"
    top_n: int = 3
    rebalance_freq: str = "monthly"  # "monthly" | "weekly"
    neutralize: bool = True


def run_multifactor_selection_with_benchmark(
    snapshot: MarketDataSnapshot,
    fundamentals: list[FundamentalRecord],
    index_members: list[IndexMemberRecord],
    run_cfg: RunConfig,
    mf_cfg: MultiFactorConfig,
    *,
    calendar: CalendarService | None = None,
) -> dict[str, Any]:
    """Run PIT A-share multi-factor stock selection with L2 equal-weight constituent benchmark."""
    cal = calendar or CalendarService()
    if not mf_cfg.factor_weights:
        raise ValueError("多因子选股至少需要一个因子权重")

    rebalance_log: list[dict[str, Any]] = []
    state = {"last_key": None, "seq": 0}

    def _on_eod(today: date, snap: MarketDataSnapshot, ledger: Ledger, cal_svc: CalendarService) -> list[Signal]:
        if not cal_svc.is_open("cn", today):
            return []
        key = (today.isocalendar().year, today.isocalendar().week) if mf_cfg.rebalance_freq == "weekly" else (today.year, today.month)
        if state["last_key"] == key:
            return []
        state["last_key"] = key

        members = sorted(pit_index_members(index_members, mf_cfg.index_id, today))
        if not members:
            return []

        composite: dict[str, float] = {}
        weight_sum: dict[str, float] = {}
        for fkey, fw in mf_cfg.factor_weights.items():
            if fw == 0:
                continue
            raw = compute_raw_factor_cross_section(fkey, members, today, snap, fundamentals)
            proc = process_cross_section(raw, today, fundamentals, neutralize=mf_cfg.neutralize)
            for iid, z in proc.items():
                composite[iid] = composite.get(iid, 0.0) + fw * z
                weight_sum[iid] = weight_sum.get(iid, 0.0) + abs(fw)

        scored = [
            (composite[iid] / weight_sum[iid], iid)
            for iid in composite
            if weight_sum.get(iid, 0.0) > 0
        ]
        scored.sort(key=lambda x: (-x[0], x[1]))
        selected = scored[: max(1, mf_cfg.top_n)]
        slot_w = ONE / D(max(1, len(selected))) if selected else ZERO
        target_weights = {iid: slot_w for _, iid in selected}

        # Portfolio equity & net sell/buy signals
        all_a = [iid for iid, inst in snap.instruments.items() if inst.asset_class == AssetClass.A_SHARE]
        cur_prices: dict[str, Decimal] = {}
        mv = ZERO
        for iid in all_a:
            px = snap.latest_bar_close(iid, today)
            if px is not None:
                cur_prices[iid] = px
                mv += q_money(ledger.total_shares(iid) * px)
        total_eq = mv + ledger.cash.total

        sig_time = datetime(today.year, today.month, today.day, 15, 0, tzinfo=CN_TZ)
        sells: list[Signal] = []
        buys: list[Signal] = []

        for iid in all_a:
            held = ledger.total_shares(iid)
            px = cur_prices.get(iid)
            if held <= ZERO or px is None:
                continue
            if iid not in target_weights:
                state["seq"] += 1
                sells.append(
                    Signal(f"mf_0_sell_{state['seq']:05d}", iid, OrderSide.SELL, sig_time, target_shares=held, reason="multifactor_exit")
                )

        for iid, w in sorted(target_weights.items()):
            px = cur_prices.get(iid)
            if px is None:
                continue
            held_val = q_money(ledger.total_shares(iid) * px)
            tgt_val = q_money(total_eq * w)
            deficit = tgt_val - held_val
            if deficit > q_money(total_eq * D("0.03")):
                state["seq"] += 1
                buys.append(
                    Signal(f"mf_1_buy_{state['seq']:05d}", iid, OrderSide.BUY, sig_time, target_amount=deficit, reason="multifactor_entry")
                )

        rebalance_log.append(
            {
                "date": today.isoformat(),
                "universe_count": len(members),
                "selected": [
                    {"instrument_id": iid, "composite_score": round(sc, 4), "weight": str(slot_w.quantize(D("0.01")))}
                    for sc, iid in selected
                ],
            }
        )
        return sells + buys

    report = BacktestEngine(snapshot, run_cfg, calendar=cal).run([], on_eod_signals=_on_eod)

    # L2 Benchmark: equal-weight Buy-and-Hold on initial non-ST constituents
    init_members = [
        iid
        for iid in sorted(pit_index_members(index_members, mf_cfg.index_id, run_cfg.start_date))
        if iid in snapshot.instruments
        and snapshot.instruments[iid].status_on(run_cfg.start_date) == InstrumentStatus.NORMAL
    ]
    bm_alloc = {iid: ONE / D(len(init_members)) for iid in init_members} if init_members else {}
    bm_plan = build_buy_and_hold_plan(
        snapshot, bm_alloc, run_cfg.start_date, run_cfg.end_date, run_cfg.initial_cash, calendar=cal
    )
    bm_cfg = RunConfig(
        run_name=f"{run_cfg.run_name}_bm_ew_constituents",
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

    excess_ret = round(
        float(report.metrics["total_return_pct"]) - float(bm_report.metrics["total_return_pct"]), 4
    )
    report.metrics["benchmark_name"] = f"成分股等权买入持有 ({len(init_members)} 只)"
    report.metrics["benchmark_return_pct"] = bm_report.metrics["total_return_pct"]
    report.metrics["benchmark_max_drawdown_pct"] = bm_report.metrics["max_drawdown_pct"]
    report.metrics["excess_return_pct"] = excess_ret
    report.metrics["rebalance_count"] = len(rebalance_log)
    report.metrics["benchmark_nav"] = [
        {"nav_date": n.nav_date.isoformat(), "unit_nav": str(n.unit_nav)}
        for n in bm_report.nav_actual
    ]

    return {
        "report": report,
        "benchmark_report": bm_report,
        "rebalance_log": rebalance_log,
        "verification_level": "L2",
    }


# --- Controlled V0.3 A-share Multi-Factor Sample ---


def build_v03_ashare_multifactor_bundle(
    snapshot_id: str = "v03_ashare_multifactor_sample_2026h1",
) -> tuple[MarketDataSnapshot, list[FundamentalRecord], list[IndexMemberRecord]]:
    """Build a controlled 10-stock A-share dataset with PIT financial revisions & constituent changes."""
    # (code, industry, base_px, daily_drift, pe, pb, roe, rev_yoy, mcap_bn, status)
    specs = [
        ("600001", "金融", 10.0, 0.0014, 7.5, 0.85, 14.0, 8.0, 120.0, InstrumentStatus.NORMAL),
        ("600002", "金融", 12.0, 0.0004, 15.0, 1.40, 8.5, 3.0, 90.0, InstrumentStatus.NORMAL),
        ("600003", "消费", 25.0, 0.0018, 14.0, 2.20, 22.0, 18.0, 180.0, InstrumentStatus.NORMAL),
        ("600004", "消费", 18.0, -0.0003, 35.0, 4.50, 6.0, -2.0, 60.0, InstrumentStatus.NORMAL),
        ("600005", "科技", 20.0, 0.0020, 18.0, 2.80, 19.5, 28.0, 80.0, InstrumentStatus.NORMAL),
        ("600006", "科技", 30.0, -0.0006, 65.0, 6.20, 4.0, -5.0, 50.0, InstrumentStatus.NORMAL),
        ("600007", "科技", 15.0, 0.0010, 22.0, 3.10, 15.0, 15.0, 40.0, InstrumentStatus.NORMAL),
        ("600008", "消费", 16.0, 0.0012, 16.0, 2.00, 17.5, 14.0, 70.0, InstrumentStatus.NORMAL),
        # Exits index on 2026-03-01
        ("000009", "金融", 9.0, -0.0005, 28.0, 2.50, 5.0, -4.0, 35.0, InstrumentStatus.NORMAL),
        # Enters index on 2026-03-02
        ("000010", "科技", 14.0, 0.0022, 13.0, 1.90, 21.0, 32.0, 55.0, InstrumentStatus.NORMAL),
        # ST stock: always excluded from investable universe
        ("600ST1", "综合", 5.0, 0.0002, 12.0, 1.10, 10.0, 1.0, 10.0, InstrumentStatus.ST),
    ]

    instruments: dict[str, Instrument] = {}
    bars: dict[tuple[str, date], DailyBar] = {}
    fundamentals: list[FundamentalRecord] = []
    members: list[IndexMemberRecord] = []

    for code, ind, base_px, drift, pe, pb, roe, rev_yoy, mcap_bn, st in specs:
        iid = f"ASHARE:{code}"
        instruments[iid] = Instrument(iid, code, "cn", AssetClass.A_SHARE, Board.MAIN, status=st)

        # Historical constituents
        if code == "000009":
            members.append(IndexMemberRecord("INDEX:CSI_SAMPLE", iid, date(2025, 1, 1), date(2026, 3, 1)))
        elif code == "000010":
            members.append(IndexMemberRecord("INDEX:CSI_SAMPLE", iid, date(2026, 3, 2), None))
        else:
            members.append(IndexMemberRecord("INDEX:CSI_SAMPLE", iid, date(2025, 1, 1), None))

        # Initial 2025Q3 fundamental disclosed on 2025-10-25
        fundamentals.append(
            FundamentalRecord(
                instrument_id=iid,
                report_period="2025Q3",
                available_at=datetime(2025, 10, 25, 18, 0, tzinfo=CN_TZ),
                revision=1,
                pe_ttm=D(str(pe)),
                pb=D(str(pb)),
                roe=D(str(roe)),
                revenue_yoy=D(str(rev_yoy)),
                market_cap=D(str(mcap_bn)) * D("1000000000"),
                industry=ind,
            )
        )
        # 2025Q4 initial disclosure on 2026-01-20
        fundamentals.append(
            FundamentalRecord(
                instrument_id=iid,
                report_period="2025Q4",
                available_at=datetime(2026, 1, 20, 18, 0, tzinfo=CN_TZ),
                revision=1,
                pe_ttm=D(str(pe)),
                pb=D(str(pb)),
                roe=D(str(roe)),
                revenue_yoy=D(str(rev_yoy)),
                market_cap=D(str(mcap_bn)) * D("1000000000"),
                industry=ind,
            )
        )
        # Revision 2 for 600002 disclosed on 2026-03-20 (ROE restated downward from 8.5 to 3.0)
        if code == "600002":
            fundamentals.append(
                FundamentalRecord(
                    instrument_id=iid,
                    report_period="2025Q4",
                    available_at=datetime(2026, 3, 20, 18, 0, tzinfo=CN_TZ),
                    revision=2,
                    pe_ttm=D("25.0"),
                    pb=D("1.60"),
                    roe=D("3.0"),
                    revenue_yoy=D("-5.0"),
                    market_cap=D("85000000000"),
                    industry=ind,
                )
            )

        # Daily bars from 2025-10-01 to 2026-06-30
        cur = date(2025, 10, 1)
        idx = 0
        prev_c = D(str(base_px)).quantize(D("0.01"))
        while cur <= date(2026, 6, 30):
            if cur.weekday() < 5:
                wave = 0.015 * math.sin((idx + hash(code) % 7) / 9.0)
                px = max(
                    D("1.00"),
                    D(round(base_px * ((1.0 + drift) ** idx) * (1.0 + wave), 2)).quantize(D("0.01")),
                )
                bars[(iid, cur)] = DailyBar(
                    instrument_id=iid,
                    trade_date=cur,
                    open=px,
                    high=px + D("0.10"),
                    low=max(D("0.50"), px - D("0.10")),
                    close=px,
                    prev_close=prev_c,
                    volume=D("800000"),
                    available_at=datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ),
                )
                prev_c = px
                idx += 1
            cur += timedelta(days=1)

    snap = MarketDataSnapshot(
        snapshot_id=snapshot_id,
        instruments=instruments,
        bars=bars,
        data_nature="synthetic",
    )
    return snap, fundamentals, members
