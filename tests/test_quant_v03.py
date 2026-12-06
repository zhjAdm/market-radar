"""V0.3 acceptance tests: PIT financial revisions, historical constituents, Factor Lab, and Multi-Factor A-share selection."""

from datetime import date, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.quant import (
    CN_TZ,
    D,
    MultiFactorConfig,
    RunConfig,
    build_v03_ashare_multifactor_bundle,
    evaluate_factor_lab,
    neutralize_industry_and_size,
    pit_fundamental,
    pit_index_members,
    run_multifactor_selection_with_benchmark,
    winsorize_mad,
    zscore_standardize,
)


def test_pit_fundamental_announcement_and_revision():
    _, fundamentals, _ = build_v03_ashare_multifactor_bundle()

    # Before 2025Q4 disclosure (2026-01-20 18:00): sees 2025Q3 rev 1
    f_before = pit_fundamental(fundamentals, "ASHARE:600002", datetime(2026, 1, 20, 15, 0, tzinfo=CN_TZ))
    assert f_before is not None
    assert f_before.report_period == "2025Q3"
    assert f_before.revision == 1
    assert f_before.roe == D("8.5")

    # After 2025Q4 initial disclosure, before 2026-03-20 revision: sees 2025Q4 rev 1
    f_rev1 = pit_fundamental(fundamentals, "ASHARE:600002", datetime(2026, 3, 20, 15, 0, tzinfo=CN_TZ))
    assert f_rev1 is not None
    assert f_rev1.report_period == "2025Q4"
    assert f_rev1.revision == 1
    assert f_rev1.roe == D("8.5")

    # After 2026-03-20 18:00 restatement: sees 2025Q4 rev 2 (restated ROE = 3.0)
    f_rev2 = pit_fundamental(fundamentals, "ASHARE:600002", datetime(2026, 3, 21, 9, 30, tzinfo=CN_TZ))
    assert f_rev2 is not None
    assert f_rev2.report_period == "2025Q4"
    assert f_rev2.revision == 2
    assert f_rev2.roe == D("3.0")


def test_pit_historical_index_constituents_and_st_exclusion():
    snap, fundamentals, members = build_v03_ashare_multifactor_bundle()

    feb_members = pit_index_members(members, "INDEX:CSI_SAMPLE", date(2026, 2, 15))
    assert "ASHARE:000009" in feb_members
    assert "ASHARE:000010" not in feb_members

    mar_members = pit_index_members(members, "INDEX:CSI_SAMPLE", date(2026, 3, 10))
    assert "ASHARE:000009" not in mar_members
    assert "ASHARE:000010" in mar_members

    # Cross-sectional processing sanity checks
    w = winsorize_mad({"a": 1.0, "b": 2.0, "c": 2.5, "d": 3.0, "outlier": 100.0})
    assert w["outlier"] < 50.0
    z = zscore_standardize(w)
    assert abs(sum(z.values())) < 1e-9
    n = neutralize_industry_and_size(
        {"a": 1.0, "b": 3.0, "c": 2.0, "d": 4.0},
        {"a": "金融", "b": "金融", "c": "科技", "d": "科技"},
        {"a": 20.0, "b": 22.0, "c": 21.0, "d": 23.0},
    )
    assert len(n) == 4


def test_factor_lab_rank_ic_and_quantile_returns():
    snap, fundamentals, members = build_v03_ashare_multifactor_bundle()
    res = evaluate_factor_lab(
        "quality_roe",
        snap,
        fundamentals,
        members,
        start_date=date(2025, 11, 3),
        end_date=date(2026, 6, 30),
        forward_days=10,
        quantiles=5,
        neutralize=True,
    )
    assert res["periods_evaluated"] >= 5
    assert res["avg_coverage_pct"] > 80.0
    assert res["mean_rank_ic"] is not None
    assert res["mean_rank_ic"] > 0  # High ROE stocks have higher drift in controlled dataset
    assert res["long_short_spread_pct"] is not None
    assert res["long_short_spread_pct"] > 0  # Q5 outperforms Q1
    assert set(res["quantile_returns_pct"].keys()) == {"Q1", "Q2", "Q3", "Q4", "Q5"}


def test_multifactor_a_share_selection_and_l2_benchmark():
    snap, fundamentals, members = build_v03_ashare_multifactor_bundle()
    cfg = RunConfig(
        run_name="v03_mf_test",
        start_date=date(2026, 1, 5),
        end_date=date(2026, 6, 30),
        initial_cash=D("200000"),
    )
    mf_cfg = MultiFactorConfig(
        factor_weights={"value_ep": 0.4, "quality_roe": 0.4, "low_vol_20d": 0.2},
        top_n=3,
        rebalance_freq="monthly",
        neutralize=True,
    )
    res = run_multifactor_selection_with_benchmark(snap, fundamentals, members, cfg, mf_cfg)
    report = res["report"]

    assert res["verification_level"] == "L2"
    assert len(res["rebalance_log"]) == 6
    # ST stock must never be selected or filled
    assert all(f.instrument_id != "ASHARE:600ST1" for f in report.fills)
    # 000010 (enters 2026-03-02) must not be selected in Jan or Feb
    for entry in res["rebalance_log"][:2]:
        assert all(s["instrument_id"] != "ASHARE:000010" for s in entry["selected"])

    assert "benchmark_return_pct" in report.metrics
    assert "excess_return_pct" in report.metrics
    assert len(report.metrics["benchmark_nav"]) == len(report.nav_actual)

    # Deterministic replay
    res2 = run_multifactor_selection_with_benchmark(snap, fundamentals, members, cfg, mf_cfg)
    assert report.fingerprint() == res2["report"].fingerprint()


def test_v03_api_end_to_end(tmp_path: Path):
    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, worker=False)
    with TestClient(app) as client:
        # 1. Factor registry
        r_fac = client.get("/api/quant/factors")
        assert r_fac.status_code == 200
        assert len(r_fac.json()["factors"]) == 8

        # 2. Factor Lab evaluation
        r_fl = client.post(
            "/api/quant/factor-lab",
            json={"factor_key": "quality_roe", "forward_days": 10, "neutralize": True},
        )
        assert r_fl.status_code == 200
        fl_res = r_fl.json()["result"]
        assert fl_res["mean_rank_ic"] > 0

        # 3. Multi-Factor A-share backtest
        r_mf = client.post(
            "/api/quant/runs",
            json={
                "snapshot_id": "v03_ashare_multifactor_sample_2026h1",
                "strategy": "multifactor_a_share",
                "start_date": "2026-01-05",
                "end_date": "2026-06-30",
                "initial_cash": "200000",
                "params": {
                    "top_n": 3,
                    "rebalance_freq": "monthly",
                    "neutralize": True,
                    "factor_weights": {"value_ep": 0.4, "quality_roe": 0.4, "low_vol_20d": 0.2},
                },
            },
        )
        assert r_mf.status_code == 200
        body = r_mf.json()
        assert body["verification_level"] == "L2"
        assert "benchmark_return_pct" in body["metrics"]
        assert len(body["rebalance_log"]) == 6
