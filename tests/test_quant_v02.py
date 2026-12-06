"""V0.2 acceptance tests: ETF rotation, index PE/PB/ERP valuation, Smart DCA, and L2 benchmarks."""

from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.quant import (
    AssetClass,
    BacktestEngine,
    Board,
    CN_TZ,
    D,
    DailyBar,
    EtfRotationConfig,
    Instrument,
    MarketDataSnapshot,
    RunConfig,
    SmartDcaConfig,
    SnapshotStore,
    build_controlled_index_valuations,
    build_v02_etf_rotation_snapshot,
    compute_valuation_summary,
    fetch_and_freeze_real_etf_snapshot,
    run_etf_rotation_with_benchmark,
    run_smart_dca_with_benchmark,
)


def test_index_valuation_pit_percentiles_and_erp():
    series_map = build_controlled_index_valuations()
    hs300 = series_map["INDEX:000300"]

    # Strict PIT: as_of 2026-01-15 15:00 must only see records up to 2026-01-15
    dt_jan = datetime(2026, 1, 15, 15, 0, tzinfo=CN_TZ)
    s_jan = compute_valuation_summary(hs300, dt_jan)
    assert s_jan is not None
    assert s_jan.as_of_date == date(2026, 1, 15)
    assert s_jan.erp == (s_jan.earnings_yield - s_jan.bond_yield_10y).quantize(D("0.01"))
    assert s_jan.zone in ("低估区", "正常区", "高估区")

    dt_jun = datetime(2026, 6, 30, 15, 0, tzinfo=CN_TZ)
    s_jun = compute_valuation_summary(hs300, dt_jun)
    assert s_jun is not None
    assert s_jun.sample_days > s_jan.sample_days


def test_etf_rotation_historical_pool_ma_filter_liquidity_and_l2_benchmark():
    snap = build_v02_etf_rotation_snapshot()
    cfg = RunConfig(
        run_name="v02_etf_rot_test",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 6, 30),
        initial_cash=D("100000"),
        max_participation_rate=D("0.05"),
    )
    rot_cfg = EtfRotationConfig(
        lookback_days=20,
        rebalance_freq="monthly",
        top_k=2,
        ma_trend_filter=20,
        min_listing_days=20,
    )
    res = run_etf_rotation_with_benchmark(snap, cfg, rot_cfg)
    report = res["report"]

    assert res["verification_level"] == "L2"
    assert len(res["rebalance_log"]) == 6  # Jan..Jun monthly rebalances

    # Late-listed ETF:515999 (listed 2026-03-02) must be excluded in Jan, Feb, and Mar
    for entry in res["rebalance_log"][:3]:
        excl = {e["instrument_id"]: e["reason"] for e in entry["excluded"]}
        assert "ETF:515999" in excl
        assert "listing_history" in excl["ETF:515999"]
        assert all(s["instrument_id"] != "ETF:515999" for s in entry["selected"])

    # From April onward, ETF:515999 has >= 20 trading days and is no longer excluded for listing history
    apr_excl = {e["instrument_id"]: e["reason"] for e in res["rebalance_log"][3]["excluded"]}
    assert "listing_history" not in apr_excl.get("ETF:515999", "")

    # L2 benchmark comparison metrics present
    assert "benchmark_return_pct" in report.metrics
    assert "excess_return_pct" in report.metrics
    assert report.metrics["rebalance_count"] == 6

    # Deterministic replay
    res2 = run_etf_rotation_with_benchmark(snap, cfg, rot_cfg)
    assert report.fingerprint() == res2["report"].fingerprint()


def test_etf_rotation_ma_trend_filter_holds_cash_in_downtrend():
    e1 = Instrument("ETF:510001", "510001", "cn", AssetClass.ETF, Board.ETF_STOCK)
    e2 = Instrument("ETF:510002", "510002", "cn", AssetClass.ETF, Board.ETF_STOCK)
    bars = {}
    cur = date(2026, 1, 1)
    idx = 0
    while cur <= date(2026, 3, 31):
        if cur.weekday() < 5:
            # Monotonically declining prices -> always below MA10
            p = max(D("0.500"), D("3.000") - D(idx) * D("0.020"))
            pc = p + D("0.020")
            for inst in (e1, e2):
                bars[(inst.instrument_id, cur)] = DailyBar(
                    inst.instrument_id, cur, p, p, p, p, pc, D("1000000")
                )
            idx += 1
        cur += timedelta(days=1)

    snap = MarketDataSnapshot("syn_downtrend", {e1.instrument_id: e1, e2.instrument_id: e2}, bars=bars)
    cfg = RunConfig("downtrend_cash", date(2026, 2, 2), date(2026, 3, 31), D("50000"))
    rot_cfg = EtfRotationConfig(lookback_days=10, rebalance_freq="monthly", top_k=2, ma_trend_filter=10, min_listing_days=10)
    res = run_etf_rotation_with_benchmark(snap, cfg, rot_cfg)

    # All candidates fail MA10 trend filter -> 100% cash, 0 fills, capital preserved!
    assert len(res["report"].fills) == 0
    assert all(entry["cash_weight"] == "1.00" for entry in res["rebalance_log"])
    assert res["report"].metrics["ending_equity"] == "50000.00"


def test_smart_dca_ma_deviation_and_valuation_vs_same_capital_regular_dca_l2():
    snap = build_v02_etf_rotation_snapshot()
    cfg = RunConfig(
        run_name="v02_smart_dca_ma",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 6, 30),
        initial_cash=D("2000"),
    )

    # 1. MA-deviation Smart DCA on mutual fund
    ma_cfg = SmartDcaConfig(
        instrument_id="FUND:110011A",
        base_amount=D("2000"),
        mode="ma_deviation",
        frequency="monthly",
        day_of_month=5,
        ma_period=20,
        low_pct=D("2"),
        deep_pct=D("5"),
        high_pct=D("3"),
    )
    res_ma = run_smart_dca_with_benchmark(snap, cfg, ma_cfg)
    assert res_ma["verification_level"] == "L2"
    assert len(res_ma["schedule_log"]) == 6
    # Verify dynamic multipliers triggered (not all 1.0x)
    mults = {s["multiplier"] for s in res_ma["schedule_log"]}
    assert len(mults) >= 2
    assert res_ma["report"].metrics["xirr_pct"] is not None
    assert res_ma["report"].metrics["benchmark_xirr_pct"] is not None
    assert res_ma["report"].metrics["xirr_excess_pct"] is not None

    # 2. Valuation-percentile Smart DCA on ETF
    val_recs = build_controlled_index_valuations()["INDEX:000300"]
    val_cfg = SmartDcaConfig(
        instrument_id="ETF:510300",
        base_amount=D("2000"),
        mode="valuation_percentile",
        frequency="monthly",
        day_of_month=5,
    )
    res_val = run_smart_dca_with_benchmark(snap, cfg, val_cfg, valuation_records=val_recs)
    assert res_val["verification_level"] == "L2"
    assert res_val["report"].metrics["benchmark_xirr_pct"] is not None


def test_v02_api_end_to_end(tmp_path: Path):
    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, worker=False)
    with TestClient(app) as client:
        # 1. Index valuation API
        r_val = client.get("/api/quant/valuation?as_of=2026-06-30")
        assert r_val.status_code == 200
        indices = r_val.json()["indices"]
        assert len(indices) == 3
        assert any(i["index_id"] == "INDEX:000300" for i in indices)

        # 2. ETF rotation L2 run via API
        r_rot = client.post(
            "/api/quant/runs",
            json={
                "snapshot_id": "v02_etf_rotation_sample_2026h1",
                "strategy": "etf_rotation",
                "start_date": "2026-01-05",
                "end_date": "2026-06-30",
                "initial_cash": "100000",
                "params": {"lookback_days": 20, "top_k": 2, "ma_trend_filter": 20, "rebalance_freq": "monthly"},
            },
        )
        assert r_rot.status_code == 200
        rot_body = r_rot.json()
        assert rot_body["verification_level"] == "L2"
        assert "benchmark_return_pct" in rot_body["metrics"]
        assert len(rot_body["rebalance_log"]) == 6

        # 3. Smart DCA L2 run via API
        r_sdca = client.post(
            "/api/quant/runs",
            json={
                "snapshot_id": "v02_etf_rotation_sample_2026h1",
                "strategy": "smart_dca",
                "start_date": "2026-01-05",
                "end_date": "2026-06-30",
                "initial_cash": "2000",
                "params": {
                    "instrument_id": "FUND:110011A",
                    "base_amount": "2000",
                    "mode": "ma_deviation",
                    "frequency": "monthly",
                    "day_of_month": 5,
                },
            },
        )
        assert r_sdca.status_code == 200
        sdca_body = r_sdca.json()
        assert sdca_body["verification_level"] == "L2"
        assert "benchmark_xirr_pct" in sdca_body["metrics"]
        assert len(sdca_body["metrics"]["benchmark_nav"]) > 10


def test_idle_cash_interest_and_full_risk_metrics():
    snap = build_v02_etf_rotation_snapshot()
    # 1. Pure idle cash earning 3.65% p.a. over 10 days -> ~10 RMB/day on 100,000 RMB
    cfg_cash = RunConfig(
        run_name="idle_interest_check",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 10),
        initial_cash=D("100000"),
        idle_cash_annual_rate=D("0.0365"),
    )
    rep_cash = BacktestEngine(snap, cfg_cash).run([])
    assert D(rep_cash.metrics["idle_cash_interest"]) >= D("100.00")
    assert D(rep_cash.metrics["ending_equity"]) > D("100000.00")
    assert rep_cash.metrics["capital_utilization_pct"] == 0.0
    assert rep_cash.metrics["turnover_pct"] == 0.0

    # 2. Full risk metrics on ETF rotation with idle cash interest enabled
    cfg_rot = RunConfig(
        run_name="rot_full_metrics",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 6, 30),
        initial_cash=D("100000"),
        idle_cash_annual_rate=D("0.015"),
    )
    res = run_etf_rotation_with_benchmark(
        snap,
        cfg_rot,
        EtfRotationConfig(lookback_days=20, top_k=2, ma_trend_filter=20),
    )
    m = res["report"].metrics
    assert m["cagr_pct"] is not None
    assert m["annual_volatility_pct"] is not None
    assert m["sharpe"] is not None
    assert m["sortino"] is not None
    assert m["turnover_pct"] > 0
    assert m["capital_utilization_pct"] > 0
    assert D(m["idle_cash_interest"]) > D("0")
    assert len(m["benchmark_nav"]) == len(res["report"].nav_actual)


@pytest.mark.asyncio
async def test_fetch_and_freeze_real_etf_snapshot_offline(tmp_path: Path):
    store = SnapshotStore(tmp_path / "snaps")

    async def _mock_fetcher(_client, inst: Instrument, days: int = 100):
        return [
            DailyBar(
                inst.instrument_id, date(2026, 6, 1), D("4.000"), D("4.050"), D("3.980"), D("4.020"), D("4.000"), D("1000000")
            ),
            DailyBar(
                inst.instrument_id, date(2026, 6, 2), D("4.020"), D("4.080"), D("4.000"), D("4.060"), D("4.020"), D("1200000")
            ),
        ]

    meta = await fetch_and_freeze_real_etf_snapshot(
        None,  # type: ignore[arg-type]
        store,
        etf_pool=(("510300", Board.ETF_STOCK), ("518880", Board.ETF_GOLD)),
        days=60,
        snapshot_id="real_etf_test_snap",
        bars_fetcher=_mock_fetcher,
    )
    assert meta["snapshot_id"] == "real_etf_test_snap"
    assert meta["fetched_symbols"] == ["510300", "518880"]

    loaded, quality = store.load("real_etf_test_snap")
    assert loaded.data_nature == "historical"
    assert quality["passed"] is True
    assert len(loaded.bars) == 4
