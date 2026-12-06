"""V0.1a synthetic acceptance test suite for the domestic quantitative engine.

Covers all 5 minimal acceptance scenarios from Section 11 of V0.2 design doc:
1. A-share limit-up/suspended/participation cap, stock-dividend odd-lot sell-all,
   and 5 RMB minimum commission vs mianwu.
2. T+1 vs T+0 intraday round-trip and 2026-07-06 Main-board ST 5% -> 10% switch.
3. ETF 1-to-2 split continuity and mutual fund 15:00 cutoff, delayed NAV PIT,
   dividend reinvest independent holding period, 7-day FIFO penalty fee, and T+3 settle.
4. Cross-asset cash availability vs withdrawability (ETF sell -> fund subscribe T+1)
   and QDII dual valuation basis (as_of_decision vs settled_actual).
5. Deterministic bit-exact replay fingerprint and external cash-flow DCA XIRR.
"""

from datetime import date, datetime
from decimal import Decimal

from market_radar.quant import (
    AssetClass,
    BacktestEngine,
    Board,
    CN_TZ,
    CalendarService,
    CorporateAction,
    CorporateActionType,
    D,
    DailyBar,
    DividendMode,
    ExternalCashFlow,
    FillPriceMode,
    FundAppStatus,
    FundNavRecord,
    Instrument,
    InstrumentStatus,
    MarketDataSnapshot,
    OrderSide,
    OrderStatus,
    RuleResolver,
    RunConfig,
    Signal,
    ValuationBasis,
)


def _dt(y: int, m: int, d: int, hh: int = 9, mm: int = 30) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=CN_TZ)


# ---------------------------------------------------------------------------
# Case 1: A-share limit-up, suspension, participation cap, odd-lot, min comm
# ---------------------------------------------------------------------------


def test_a_share_limit_up_suspended_and_participation_cap():
    stock = Instrument(
        instrument_id="ASHARE:600519",
        symbol="600519",
        market="cn",
        asset_class=AssetClass.A_SHARE,
        board=Board.MAIN,
    )
    bars = {
        # 2026-06-01 (Mon): normal day, EOD signal emitted
        (stock.instrument_id, date(2026, 6, 1)): DailyBar(
            stock.instrument_id, date(2026, 6, 1), D("10.00"), D("10.20"), D("9.90"), D("10.00"), D("10.00"), D("100000")
        ),
        # 2026-06-02 (Tue): one-word limit-up (10.00 * 1.10 = 11.00) -> blocked
        (stock.instrument_id, date(2026, 6, 2)): DailyBar(
            stock.instrument_id, date(2026, 6, 2), D("11.00"), D("11.00"), D("11.00"), D("11.00"), D("10.00"), D("50000")
        ),
        # 2026-06-03 (Wed): suspended -> blocked
        (stock.instrument_id, date(2026, 6, 3)): DailyBar(
            stock.instrument_id, date(2026, 6, 3), D("11.00"), D("11.00"), D("11.00"), D("11.00"), D("11.00"), D("0"), suspended=True
        ),
        # 2026-06-04 (Thu): thin volume 6000 -> 5% cap = 300 shares (requested 1000 -> partial 300)
        (stock.instrument_id, date(2026, 6, 4)): DailyBar(
            stock.instrument_id, date(2026, 6, 4), D("11.00"), D("11.20"), D("10.80"), D("11.10"), D("11.00"), D("6000")
        ),
    }
    snap = MarketDataSnapshot(snapshot_id="syn_case1a", instruments={stock.instrument_id: stock}, bars=bars)
    cfg = RunConfig(
        run_name="case1_blocks",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 4),
        initial_cash=D("50000"),
        max_participation_rate=D("0.05"),
    )
    signals = [
        Signal("s1", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 15, 0), target_shares=D("1000")),
        Signal("s2", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 2, 15, 0), target_shares=D("1000")),
        Signal("s3", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 3, 15, 0), target_shares=D("1000")),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    assert report.orders[0].status == OrderStatus.REJECTED
    assert report.orders[0].reject_reason == "limit_up_blocked"
    assert report.orders[1].status == OrderStatus.REJECTED
    assert report.orders[1].reject_reason == "suspended_or_no_volume"
    assert report.orders[2].status == OrderStatus.PARTIAL
    assert report.orders[2].filled_shares == D("300")
    assert report.orders[2].reject_reason == "liquidity_participation_capped"


def test_a_share_stock_dividend_odd_lot_must_sell_all():
    stock = Instrument(
        instrument_id="ASHARE:000001",
        symbol="000001",
        market="cn",
        asset_class=AssetClass.A_SHARE,
        board=Board.MAIN,
    )
    bars = {
        (stock.instrument_id, date(2026, 6, 1)): DailyBar(
            stock.instrument_id, date(2026, 6, 1), D("10.00"), D("10.10"), D("9.90"), D("10.00"), D("10.00"), D("100000")
        ),
        (stock.instrument_id, date(2026, 6, 2)): DailyBar(
            stock.instrument_id, date(2026, 6, 2), D("6.67"), D("6.70"), D("6.60"), D("6.67"), D("6.67"), D("100000")
        ),
        (stock.instrument_id, date(2026, 6, 3)): DailyBar(
            stock.instrument_id, date(2026, 6, 3), D("6.70"), D("6.80"), D("6.65"), D("6.70"), D("6.67"), D("100000")
        ),
    }
    # 10送5 on 2026-06-02 -> 100 shares become 150 shares (50 odd-lot shares)
    ca = CorporateAction(
        action_id="ca_bonus_1",
        instrument_id=stock.instrument_id,
        ex_date=date(2026, 6, 2),
        action_type=CorporateActionType.STOCK_DIVIDEND,
        stock_ratio=D("0.5"),
    )
    snap = MarketDataSnapshot(
        snapshot_id="syn_odd_lot",
        instruments={stock.instrument_id: stock},
        bars=bars,
        corporate_actions=(ca,),
    )
    cfg = RunConfig(
        run_name="case1_odd_lot",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 3),
        initial_cash=D("10000"),
    )
    signals = [
        # Buy 100 shares on 2026-06-01 morning
        Signal("b1", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 35), target_shares=D("100")),
        # On 2026-06-02 (hold 150): try selling 30 (partial odd lot) -> rejected
        Signal("s_bad", stock.instrument_id, OrderSide.SELL, _dt(2026, 6, 2, 10, 0), target_shares=D("30")),
        # Sell exact odd lot 50 -> filled (100 left)
        Signal("s_odd_ok", stock.instrument_id, OrderSide.SELL, _dt(2026, 6, 2, 11, 0), target_shares=D("50")),
        # Sell remaining 100 -> filled
        Signal("s_rem", stock.instrument_id, OrderSide.SELL, _dt(2026, 6, 3, 10, 0), target_shares=D("100")),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    assert report.orders[0].status == OrderStatus.FILLED
    assert report.orders[1].status == OrderStatus.REJECTED
    assert report.orders[1].reject_reason == "odd_lot_must_sell_all"
    assert report.orders[2].status == OrderStatus.FILLED
    assert report.orders[2].filled_shares == D("50")
    assert report.orders[3].status == OrderStatus.FILLED
    assert report.orders[3].filled_shares == D("100")


def test_a_share_min_commission_5rmb_vs_mianwu():
    stock = Instrument(
        instrument_id="ASHARE:601398",
        symbol="601398",
        market="cn",
        asset_class=AssetClass.A_SHARE,
        board=Board.MAIN,
    )
    bars = {
        (stock.instrument_id, date(2026, 6, 1)): DailyBar(
            stock.instrument_id, date(2026, 6, 1), D("10.00"), D("10.00"), D("10.00"), D("10.00"), D("10.00"), D("100000")
        ),
    }
    snap = MarketDataSnapshot(snapshot_id="syn_comm", instruments={stock.instrument_id: stock}, bars=bars)
    signals = [Signal("b1", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 35), target_shares=D("100"))]

    # Default: 5 RMB minimum commission on 1000 RMB notional
    r_min5 = BacktestEngine(
        snap,
        RunConfig("min5", date(2026, 6, 1), date(2026, 6, 1), D("10000")),
    ).run(signals)
    assert r_min5.fills[0].commission == D("5.00")

    # Mianwu (min_commission=0): 1000 * 0.00025 = 0.25 RMB
    r_free = BacktestEngine(
        snap,
        RunConfig("mianwu", date(2026, 6, 1), date(2026, 6, 1), D("10000"), rule_overrides={"min_commission": D("0")}),
    ).run(signals)
    assert r_free.fills[0].commission == D("0.25")


# ---------------------------------------------------------------------------
# Case 2: T+1 vs T+0 & 2026-07-06 Main-board ST 5% -> 10% switch
# ---------------------------------------------------------------------------


def test_t_plus_1_vs_t_plus_0_round_trip():
    stock = Instrument("ASHARE:600000", "600000", "cn", AssetClass.A_SHARE, Board.MAIN)
    gold_etf = Instrument("ETF:518880", "518880", "cn", AssetClass.ETF, Board.ETF_GOLD)
    bars = {
        (stock.instrument_id, date(2026, 6, 1)): DailyBar(
            stock.instrument_id, date(2026, 6, 1), D("10.00"), D("10.20"), D("9.90"), D("10.10"), D("10.00"), D("100000")
        ),
        (gold_etf.instrument_id, date(2026, 6, 1)): DailyBar(
            gold_etf.instrument_id, date(2026, 6, 1), D("5.000"), D("5.050"), D("4.980"), D("5.020"), D("5.000"), D("100000")
        ),
    }
    snap = MarketDataSnapshot(
        snapshot_id="syn_t0_t1",
        instruments={stock.instrument_id: stock, gold_etf.instrument_id: gold_etf},
        bars=bars,
    )
    cfg = RunConfig("t0_t1", date(2026, 6, 1), date(2026, 6, 1), D("50000"))
    signals = [
        Signal("b_stk", stock.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 35), target_shares=D("100")),
        Signal("b_etf", gold_etf.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 36), target_shares=D("100")),
        Signal("s_stk", stock.instrument_id, OrderSide.SELL, _dt(2026, 6, 1, 14, 0), target_shares=D("100")),
        Signal("s_etf", gold_etf.instrument_id, OrderSide.SELL, _dt(2026, 6, 1, 14, 1), target_shares=D("100")),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    by_sig = {o.signal_id: o for o in report.orders}
    assert by_sig["b_stk"].status == OrderStatus.FILLED
    assert by_sig["s_stk"].status == OrderStatus.REJECTED
    assert by_sig["s_stk"].reject_reason == "t_plus_1_locked"
    assert by_sig["b_etf"].status == OrderStatus.FILLED
    assert by_sig["s_etf"].status == OrderStatus.FILLED


def test_st_price_limit_regime_switch_2026_07_06():
    st_stock = Instrument(
        instrument_id="ASHARE:600ST1",
        symbol="600ST1",
        market="cn",
        asset_class=AssetClass.A_SHARE,
        board=Board.MAIN,
        status=InstrumentStatus.ST,
    )
    resolver = RuleResolver()
    before = resolver.resolve(st_stock, date(2026, 7, 3))
    after = resolver.resolve(st_stock, date(2026, 7, 6))
    assert before.get("limit_up_pct") == D("0.05")
    assert after.get("limit_up_pct") == D("0.10")
    assert before.version_id != after.version_id

    bars = {
        # 2026-07-03 (Fri): +5% limit -> open 10.50 is limit-up blocked
        (st_stock.instrument_id, date(2026, 7, 3)): DailyBar(
            st_stock.instrument_id, date(2026, 7, 3), D("10.50"), D("10.50"), D("10.50"), D("10.50"), D("10.00"), D("100000")
        ),
        # 2026-07-06 (Mon): +10% limit -> open 10.60 is tradable (not limit-up)
        (st_stock.instrument_id, date(2026, 7, 6)): DailyBar(
            st_stock.instrument_id, date(2026, 7, 6), D("10.60"), D("10.80"), D("10.40"), D("10.70"), D("10.00"), D("100000")
        ),
    }
    snap = MarketDataSnapshot("syn_st_2026", {st_stock.instrument_id: st_stock}, bars=bars)
    cfg = RunConfig("st_switch", date(2026, 7, 3), date(2026, 7, 6), D("50000"))
    signals = [
        Signal("b_pre", st_stock.instrument_id, OrderSide.BUY, _dt(2026, 7, 3, 9, 35), target_shares=D("100")),
        Signal("b_post", st_stock.instrument_id, OrderSide.BUY, _dt(2026, 7, 6, 9, 35), target_shares=D("100")),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    assert report.orders[0].status == OrderStatus.REJECTED
    assert report.orders[0].reject_reason == "limit_up_blocked"
    assert report.orders[1].status == OrderStatus.FILLED
    assert report.orders[0].rule_version != report.orders[1].rule_version


# ---------------------------------------------------------------------------
# Case 3: ETF 1-to-2 split & Fund cutoff, delayed NAV, reinvest FIFO 7-day fee
# ---------------------------------------------------------------------------


def test_etf_1_to_2_split_continuous_equity():
    etf = Instrument("ETF:510300", "510300", "cn", AssetClass.ETF, Board.ETF_STOCK)
    bars = {
        (etf.instrument_id, date(2026, 6, 1)): DailyBar(
            etf.instrument_id, date(2026, 6, 1), D("2.000"), D("2.000"), D("2.000"), D("2.000"), D("2.000"), D("1000000")
        ),
        # 2026-06-02: 1-to-2 split, price halves to 1.000
        (etf.instrument_id, date(2026, 6, 2)): DailyBar(
            etf.instrument_id, date(2026, 6, 2), D("1.000"), D("1.000"), D("1.000"), D("1.000"), D("1.000"), D("1000000")
        ),
    }
    ca = CorporateAction(
        action_id="etf_split_1",
        instrument_id=etf.instrument_id,
        ex_date=date(2026, 6, 2),
        action_type=CorporateActionType.ETF_SPLIT,
        split_ratio=D("2"),
    )
    snap = MarketDataSnapshot("syn_etf_split", {etf.instrument_id: etf}, bars=bars, corporate_actions=(ca,))
    cfg = RunConfig("etf_split", date(2026, 6, 1), date(2026, 6, 2), D("10000"))
    signals = [Signal("b1", etf.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 35), target_shares=D("1000"))]
    report = BacktestEngine(snap, cfg).run(signals)

    assert report.nav_actual[0].market_value == D("2000.00")
    assert report.nav_actual[1].market_value == D("2000.00")
    assert report.nav_actual[0].total_equity == report.nav_actual[1].total_equity


def test_fund_cutoff_delayed_nav_reinvest_fifo_7day_penalty_and_settle():
    fund = Instrument(
        instrument_id="FUND:110011A",
        symbol="110011",
        market="fund",
        asset_class=AssetClass.MUTUAL_FUND,
        board=Board.FUND_DOMESTIC,
        share_class="A",
        dividend_mode=DividendMode.REINVEST,
    )
    navs = {
        # 2026-06-01 NAV delayed until 2026-06-03 10:00!
        (fund.instrument_id, date(2026, 6, 1)): FundNavRecord(
            fund.instrument_id, date(2026, 6, 1), D("1.0000"), _dt(2026, 6, 3, 10, 0)
        ),
        (fund.instrument_id, date(2026, 6, 2)): FundNavRecord(
            fund.instrument_id, date(2026, 6, 2), D("1.0200"), _dt(2026, 6, 2, 22, 0)
        ),
        (fund.instrument_id, date(2026, 6, 15)): FundNavRecord(
            fund.instrument_id, date(2026, 6, 15), D("1.0000"), _dt(2026, 6, 15, 22, 0)
        ),
        (fund.instrument_id, date(2026, 6, 17)): FundNavRecord(
            fund.instrument_id, date(2026, 6, 17), D("1.0000"), _dt(2026, 6, 17, 22, 0)
        ),
    }
    # Cash dividend reinvested on 2026-06-15 -> creates a new lot with holding_start_date = 2026-06-15
    ca_reinv = CorporateAction(
        action_id="fund_div_reinv_1",
        instrument_id=fund.instrument_id,
        ex_date=date(2026, 6, 15),
        action_type=CorporateActionType.CASH_DIVIDEND,
        cash_per_share=D("0.10"),
        dividend_mode=DividendMode.REINVEST,
        reinvest_nav=D("1.0000"),
        reinvest_confirm_date=date(2026, 6, 15),
    )
    snap = MarketDataSnapshot(
        snapshot_id="syn_fund_life",
        instruments={fund.instrument_id: fund},
        fund_navs=navs,
        corporate_actions=(ca_reinv,),
    )
    cfg = RunConfig("fund_lifecycle", date(2026, 6, 1), date(2026, 6, 24), D("20000"))
    signals = [
        # Before 15:00 cutoff on 2026-06-01 -> effective_nav_date = 2026-06-01
        Signal("sub_before", fund.instrument_id, OrderSide.SUBSCRIBE, _dt(2026, 6, 1, 14, 30), target_amount=D("10000")),
        # After 15:00 cutoff on 2026-06-01 -> effective_nav_date = 2026-06-02
        Signal("sub_after", fund.instrument_id, OrderSide.SUBSCRIBE, _dt(2026, 6, 1, 15, 5), target_amount=D("5000")),
        # Redeem ALL shares on 2026-06-17 before 15:00 -> confirm 2026-06-18 (reinvest lot held 3 days < 7!)
        Signal("red_all", fund.instrument_id, OrderSide.REDEEM, _dt(2026, 6, 17, 14, 0)),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    app_sub1, app_sub2, app_red = report.fund_applications
    assert app_sub1.effective_nav_date == date(2026, 6, 1)
    assert app_sub2.effective_nav_date == date(2026, 6, 2)
    # 1-discount A-class fee: 10000 / 1.0015 = 9985.02, fee = 14.98
    assert app_sub1.fee == D("14.98")
    assert app_sub1.status == FundAppStatus.SETTLED
    assert app_sub2.status == FundAppStatus.SETTLED

    # Verify delayed NAV: sub1 cash stayed frozen through 2026-06-02 and only confirmed on 2026-06-03
    confirm_entry = next(c for c in report.cash_entries if c.event_key == f"fsub_confirm:{app_sub1.app_id}")
    assert confirm_entry.timestamp.date() == date(2026, 6, 3)

    # Verify FIFO redemption breakdown: original lots (>= 7 days -> 0.005), reinvest lot (3 days -> 0.015)
    assert app_red.status == FundAppStatus.SETTLED
    assert len(app_red.holding_fee_breakdown) == 3
    by_src = [b["fee_rate"] for b in app_red.holding_fee_breakdown]
    assert by_src == ["0.005", "0.005", "0.015"]
    assert app_red.holding_fee_breakdown[2]["source"] == "dividend_reinvest"
    assert app_red.holding_fee_breakdown[2]["holding_days"] == 3

    # Verify in-transit on confirm date (2026-06-18) and settled into withdrawable on T+3 (2026-06-23, skipping Dragon Boat 6/19)
    in_transit_entry = next(c for c in report.cash_entries if c.event_key == f"fred_confirm:{app_red.app_id}")
    settle_entry = next(c for c in report.cash_entries if c.event_key == f"fred_settle:{app_red.app_id}")
    assert in_transit_entry.in_transit_delta == app_red.net_amount
    assert settle_entry.in_transit_delta == -app_red.net_amount
    assert settle_entry.withdrawable_delta == app_red.net_amount
    assert settle_entry.timestamp.date() == app_red.settle_date


# ---------------------------------------------------------------------------
# Case 4: Cross-asset available vs withdrawable & QDII dual valuation basis
# ---------------------------------------------------------------------------


def test_cross_asset_sell_etf_then_subscribe_fund_deferred_to_t1():
    etf = Instrument("ETF:518880", "518880", "cn", AssetClass.ETF, Board.ETF_GOLD)
    fund = Instrument("FUND:000216C", "000216", "fund", AssetClass.MUTUAL_FUND, Board.FUND_DOMESTIC, share_class="C")
    bars = {
        (etf.instrument_id, date(2026, 6, 1)): DailyBar(
            etf.instrument_id, date(2026, 6, 1), D("5.000"), D("5.000"), D("5.000"), D("5.000"), D("5.000"), D("1000000")
        ),
        (etf.instrument_id, date(2026, 6, 2)): DailyBar(
            etf.instrument_id, date(2026, 6, 2), D("5.000"), D("5.000"), D("5.000"), D("5.000"), D("5.000"), D("1000000")
        ),
    }
    navs = {
        (fund.instrument_id, date(2026, 6, 1)): FundNavRecord(fund.instrument_id, date(2026, 6, 1), D("1.0000"), _dt(2026, 6, 1, 22, 0)),
        (fund.instrument_id, date(2026, 6, 2)): FundNavRecord(fund.instrument_id, date(2026, 6, 2), D("1.0000"), _dt(2026, 6, 2, 22, 0)),
        (fund.instrument_id, date(2026, 6, 3)): FundNavRecord(fund.instrument_id, date(2026, 6, 3), D("1.0000"), _dt(2026, 6, 3, 22, 0)),
    }
    snap = MarketDataSnapshot(
        "syn_cross_cash",
        {etf.instrument_id: etf, fund.instrument_id: fund},
        bars=bars,
        fund_navs=navs,
    )
    cfg = RunConfig("cross_cash", date(2026, 6, 1), date(2026, 6, 4), D("5010"))
    signals = [
        # Buy 1000 ETF (5000 + 5 fee = 5005) -> 5 RMB withdrawable left
        Signal("b_etf", etf.instrument_id, OrderSide.BUY, _dt(2026, 6, 1, 9, 35), target_shares=D("1000")),
        # T+0 sell ETF at 10:00 -> 4995 becomes available, still NOT withdrawable!
        Signal("s_etf", etf.instrument_id, OrderSide.SELL, _dt(2026, 6, 1, 10, 0), target_shares=D("1000")),
        # Try subscribing 4000 to off-exchange fund at 14:00 same day (defer_on_block=True)
        Signal("sub_fund", fund.instrument_id, OrderSide.SUBSCRIBE, _dt(2026, 6, 1, 14, 0), target_amount=D("4000"), defer_on_block=True),
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    sub_order = next(o for o in report.orders if o.signal_id == "sub_fund")
    assert sub_order.status == OrderStatus.FILLED
    # Must have been deferred from 2026-06-01 to 2026-06-02 after T+1 withdrawable unlock
    assert len(report.fund_applications) == 1
    assert report.fund_applications[0].effective_nav_date == date(2026, 6, 2)
    assert report.fund_applications[0].fee == D("0.00")  # C-class 0 subscribe fee


def test_qdii_dual_valuation_basis_as_of_decision_vs_settled_actual():
    qdii = Instrument(
        instrument_id="FUND:050025A",
        symbol="050025",
        market="fund",
        asset_class=AssetClass.MUTUAL_FUND,
        board=Board.FUND_QDII,
        share_class="A",
        calendar="qdii_us",
    )
    navs = {
        # 2026-06-01 NAV 1.00 disclosed on 2026-06-03 10:00 (T+2 confirm)
        (qdii.instrument_id, date(2026, 6, 1)): FundNavRecord(
            qdii.instrument_id, date(2026, 6, 1), D("1.0000"), _dt(2026, 6, 3, 10, 0)
        ),
        # 2026-06-03 NAV 1.10 disclosed on 2026-06-05 10:00 (T+2 lag!)
        (qdii.instrument_id, date(2026, 6, 3)): FundNavRecord(
            qdii.instrument_id, date(2026, 6, 3), D("1.1000"), _dt(2026, 6, 5, 10, 0)
        ),
    }
    snap = MarketDataSnapshot("syn_qdii_dual", {qdii.instrument_id: qdii}, fund_navs=navs)
    cfg = RunConfig(
        "qdii_dual",
        date(2026, 6, 1),
        date(2026, 6, 5),
        D("10000"),
        rule_overrides={"subscribe_fee_rate": D("0")},
    )
    signals = [
        Signal("sub_qdii", qdii.instrument_id, OrderSide.SUBSCRIBE, _dt(2026, 6, 1, 14, 0), target_amount=D("10000"))
    ]
    report = BacktestEngine(snap, cfg).run(signals)

    dec_jun3 = next(n for n in report.nav_decision if n.nav_date == date(2026, 6, 3))
    act_jun3 = next(n for n in report.nav_actual if n.nav_date == date(2026, 6, 3))
    assert dec_jun3.valuation_basis == ValuationBasis.AS_OF_DECISION
    assert act_jun3.valuation_basis == ValuationBasis.SETTLED_ACTUAL
    # On 2026-06-03 EOD: only 2026-06-01 NAV (1.00) is disclosed, while ex-post truth for 2026-06-03 is 1.10!
    assert dec_jun3.total_equity == D("10000.00")
    assert act_jun3.total_equity == D("11000.00")


# ---------------------------------------------------------------------------
# Case 5: Deterministic replay & DCA XIRR
# ---------------------------------------------------------------------------


def test_deterministic_replay_and_dca_xirr():
    etf = Instrument("ETF:510300", "510300", "cn", AssetClass.ETF, Board.ETF_STOCK)
    bars = {
        (etf.instrument_id, date(2026, 1, 5)): DailyBar(
            etf.instrument_id, date(2026, 1, 5), D("4.000"), D("4.050"), D("3.980"), D("4.000"), D("4.000"), D("1000000")
        ),
        (etf.instrument_id, date(2026, 4, 6)): DailyBar(
            etf.instrument_id, date(2026, 4, 6), D("4.200"), D("4.250"), D("4.180"), D("4.200"), D("4.000"), D("1000000")
        ),
        (etf.instrument_id, date(2026, 4, 7)): DailyBar(
            etf.instrument_id, date(2026, 4, 7), D("4.200"), D("4.250"), D("4.180"), D("4.200"), D("4.200"), D("1000000")
        ),
        (etf.instrument_id, date(2026, 7, 6)): DailyBar(
            etf.instrument_id, date(2026, 7, 6), D("4.400"), D("4.450"), D("4.380"), D("4.400"), D("4.200"), D("1000000")
        ),
    }
    snap = MarketDataSnapshot("syn_dca_replay", {etf.instrument_id: etf}, bars=bars)
    cfg = RunConfig(
        run_name="dca_replay",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 7, 6),
        initial_cash=D("10000"),
    )
    flows = [ExternalCashFlow("cf_q2", date(2026, 4, 7), D("10000"), "Q2 DCA deposit")]
    signals = [
        Signal("dca1", etf.instrument_id, OrderSide.BUY, _dt(2026, 1, 5, 9, 35), target_amount=D("10000")),
        Signal("dca2", etf.instrument_id, OrderSide.BUY, _dt(2026, 4, 7, 9, 35), target_amount=D("10000")),
    ]

    r1 = BacktestEngine(snap, cfg).run(signals, external_cash_flows=flows)
    r2 = BacktestEngine(snap, cfg).run(signals, external_cash_flows=flows)

    assert r1.run_id == r2.run_id
    assert r1.fingerprint() == r2.fingerprint()
    assert r1.metrics["xirr_pct"] is not None
    assert r1.metrics["xirr_pct"] > 0
    assert r1.metrics["total_return_pct"] > 0
