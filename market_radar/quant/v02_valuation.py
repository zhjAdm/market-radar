"""Index PE/PB valuation percentiles, equity-bond risk premium (ERP), and V0.2 ETF snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import math
from typing import Any

from .engine import MarketDataSnapshot
from .models import (
    AssetClass,
    Board,
    CN_TZ,
    D,
    DailyBar,
    FundNavRecord,
    Instrument,
    ZERO,
)


@dataclass(frozen=True)
class IndexValuationRecord:
    index_id: str
    index_name: str
    trade_date: date
    pe_ttm: Decimal
    pb: Decimal
    bond_yield_10y: Decimal  # percentage points, e.g. Decimal("2.15") for 2.15%
    available_at: datetime


@dataclass(frozen=True)
class ValuationSummary:
    index_id: str
    index_name: str
    as_of_date: date
    pe_ttm: Decimal
    pb: Decimal
    pe_percentile: Decimal
    pb_percentile: Decimal
    bond_yield_10y: Decimal
    earnings_yield: Decimal  # 100 / pe_ttm (%)
    erp: Decimal  # earnings_yield - bond_yield_10y (percentage points)
    erp_percentile: Decimal
    zone: str  # "低估区" | "正常区" | "高估区"
    sample_days: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_id": self.index_id,
            "index_name": self.index_name,
            "as_of_date": self.as_of_date.isoformat(),
            "pe_ttm": str(self.pe_ttm),
            "pb": str(self.pb),
            "pe_percentile": str(self.pe_percentile),
            "pb_percentile": str(self.pb_percentile),
            "bond_yield_10y": str(self.bond_yield_10y),
            "earnings_yield": str(self.earnings_yield),
            "erp": str(self.erp),
            "erp_percentile": str(self.erp_percentile),
            "zone": self.zone,
            "sample_days": self.sample_days,
        }


def _percentile(current: Decimal, history: list[Decimal]) -> Decimal:
    if not history:
        return D("50.0")
    below = sum(1 for v in history if v <= current)
    return (D(below) / D(len(history)) * D("100")).quantize(D("0.1"))


def compute_valuation_summary(
    records: list[IndexValuationRecord],
    as_of_dt: datetime,
    *,
    lookback_days: int = 1250,
) -> ValuationSummary | None:
    """Compute strict PIT index PE/PB percentiles and Equity Risk Premium (ERP)."""
    pit = [r for r in records if r.available_at <= as_of_dt and r.trade_date <= as_of_dt.date()]
    if not pit:
        return None
    pit.sort(key=lambda r: r.trade_date)
    window = pit[-lookback_days:]
    cur = window[-1]

    pes = [r.pe_ttm for r in window if r.pe_ttm > ZERO]
    pbs = [r.pb for r in window if r.pb > ZERO]
    erps = [
        (D("100") / r.pe_ttm - r.bond_yield_10y)
        for r in window
        if r.pe_ttm > ZERO
    ]

    pe_pct = _percentile(cur.pe_ttm, pes)
    pb_pct = _percentile(cur.pb, pbs)
    ey = (D("100") / cur.pe_ttm).quantize(D("0.01")) if cur.pe_ttm > ZERO else ZERO
    cur_erp = (ey - cur.bond_yield_10y).quantize(D("0.01"))
    erp_pct = _percentile(cur_erp, erps)

    if pe_pct <= D("25"):
        zone = "低估区"
    elif pe_pct >= D("75"):
        zone = "高估区"
    else:
        zone = "正常区"

    return ValuationSummary(
        index_id=cur.index_id,
        index_name=cur.index_name,
        as_of_date=cur.trade_date,
        pe_ttm=cur.pe_ttm,
        pb=cur.pb,
        pe_percentile=pe_pct,
        pb_percentile=pb_pct,
        bond_yield_10y=cur.bond_yield_10y,
        earnings_yield=ey,
        erp=cur_erp,
        erp_percentile=erp_pct,
        zone=zone,
        sample_days=len(window),
    )


def build_controlled_index_valuations(
    start_date: date = date(2025, 10, 1),
    end_date: date = date(2026, 6, 30),
) -> dict[str, list[IndexValuationRecord]]:
    """Build controlled PIT valuation histories for CSI 300, CSI 500, and Dividend Low-Vol."""
    specs = [
        ("INDEX:000300", "沪深300", 12.2, 1.8, 1.35, 0.18),
        ("INDEX:000905", "中证500", 22.5, 4.2, 1.80, 0.30),
        ("INDEX:H30269", "红利低波", 7.8, 1.0, 0.85, 0.12),
    ]
    out: dict[str, list[IndexValuationRecord]] = {s[0]: [] for s in specs}
    cur = start_date
    idx = 0
    while cur <= end_date:
        if cur.weekday() < 5:
            wave = math.sin(idx / 18.0)
            bond_y = (D("2.10") + D(round(0.15 * math.cos(idx / 25.0), 2))).quantize(D("0.01"))
            avail = datetime(cur.year, cur.month, cur.day, 15, 0, tzinfo=CN_TZ)
            for iid, name, pe_base, pe_amp, pb_base, pb_amp in specs:
                pe = D(round(pe_base + pe_amp * wave, 2)).quantize(D("0.01"))
                pb = D(round(pb_base + pb_amp * wave, 2)).quantize(D("0.01"))
                out[iid].append(
                    IndexValuationRecord(
                        index_id=iid,
                        index_name=name,
                        trade_date=cur,
                        pe_ttm=pe,
                        pb=pb,
                        bond_yield_10y=bond_y,
                        available_at=avail,
                    )
                )
            idx += 1
        cur += timedelta(days=1)
    return out


def build_v02_etf_rotation_snapshot(
    snapshot_id: str = "v02_etf_rotation_sample_2026h1",
) -> MarketDataSnapshot:
    """Build a multi-ETF + mutual fund snapshot (2025-10-01..2026-06-30) for V0.2 testing.

    Features:
    - 5 ETFs: ``ETF:510300`` (HS300), ``ETF:510500`` (CSI500), ``ETF:512890`` (Dividend),
      ``ETF:518880`` (Gold T+0), and ``ETF:515999`` (Late-listed on 2026-03-02 to test PIT pool eligibility).
    - Distinct regime trends so momentum rotation switches leaders over time, plus a
      brief downtrend window in 2026-05 to verify MA trend filter cash-holding behavior.
    - Thin volume on ``ETF:510500`` on ``2026-02-02`` (volume=2000) to verify liquidity participation cap & unfilled details.
    - ``FUND:110011A`` domestic mutual fund for Smart DCA vs Regular DCA comparison.
    """
    e300 = Instrument("ETF:510300", "510300", "cn", AssetClass.ETF, Board.ETF_STOCK)
    e500 = Instrument("ETF:510500", "510500", "cn", AssetClass.ETF, Board.ETF_STOCK)
    ediv = Instrument("ETF:512890", "512890", "cn", AssetClass.ETF, Board.ETF_STOCK)
    egold = Instrument("ETF:518880", "518880", "cn", AssetClass.ETF, Board.ETF_GOLD)
    elate = Instrument("ETF:515999", "515999", "cn", AssetClass.ETF, Board.ETF_STOCK)
    fund = Instrument("FUND:110011A", "110011", "fund", AssetClass.MUTUAL_FUND, Board.FUND_DOMESTIC, share_class="A")

    instruments = {i.instrument_id: i for i in (e300, e500, ediv, egold, elate, fund)}
    bars: dict[tuple[str, date], DailyBar] = {}
    fund_navs: dict[tuple[str, date], FundNavRecord] = {}

    cur = date(2025, 10, 1)
    end = date(2026, 6, 30)
    idx = 0
    prev: dict[str, Decimal] = {}

    def _add_bar(iid: str, d: date, close: Decimal, vol: Decimal = D("2000000")) -> None:
        pc = prev.get(iid, close)
        bars[(iid, d)] = DailyBar(
            instrument_id=iid,
            trade_date=d,
            open=close,
            high=close + D("0.010"),
            low=max(D("0.100"), close - D("0.010")),
            close=close,
            prev_close=pc,
            volume=vol,
            available_at=datetime(d.year, d.month, d.day, 15, 0, tzinfo=CN_TZ),
        )
        prev[iid] = close

    while cur <= end:
        if cur.weekday() < 5:
            # 510300: oscillates then trends up in Q2
            p300 = D(round(3.80 + 0.0025 * idx + 0.18 * math.sin(idx / 16.0), 3)).quantize(D("0.001"))
            # 510500: strong in Q4 2025 / Jan 2026, weakens in Q2
            p500 = D(round(5.20 + 0.45 * math.sin(idx / 28.0) + 0.001 * idx, 3)).quantize(D("0.001"))
            # 512890: steady dividend uptrend
            pdiv = D(round(1.10 + 0.0015 * idx + 0.04 * math.cos(idx / 20.0), 3)).quantize(D("0.001"))
            # 518880: strong gold uptrend
            pgold = D(round(5.00 + 0.0040 * idx + 0.10 * math.sin(idx / 22.0), 3)).quantize(D("0.001"))

            vol500 = D("2000") if cur == date(2026, 2, 2) else D("2000000")
            _add_bar(e300.instrument_id, cur, p300)
            _add_bar(e500.instrument_id, cur, p500, vol=vol500)
            _add_bar(ediv.instrument_id, cur, pdiv)
            _add_bar(egold.instrument_id, cur, pgold)

            # Late-listed ETF only starts trading on 2026-03-02
            if cur >= date(2026, 3, 2):
                plate = D(round(1.00 + 0.006 * (idx - 105), 3)).quantize(D("0.001"))
                _add_bar(elate.instrument_id, cur, max(D("0.500"), plate))

            # Mutual fund NAV with wave so MA-deviation Smart DCA buys more on dips
            nav = D(round(1.20 + 0.0012 * idx + 0.14 * math.sin(idx / 14.0), 4)).quantize(D("0.0001"))
            fund_navs[(fund.instrument_id, cur)] = FundNavRecord(
                instrument_id=fund.instrument_id,
                nav_date=cur,
                nav=nav,
                available_at=datetime(cur.year, cur.month, cur.day, 22, 0, tzinfo=CN_TZ),
            )
            idx += 1
        cur += timedelta(days=1)

    return MarketDataSnapshot(
        snapshot_id=snapshot_id,
        instruments=instruments,
        bars=bars,
        fund_navs=fund_navs,
        data_nature="synthetic",
    )
