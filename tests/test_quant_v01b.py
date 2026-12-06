"""V0.1b end-to-end acceptance tests: controlled 3-asset snapshot, Buy-and-Hold, DCA, SQLite repo, and API."""

from datetime import date
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.quant import (
    AssetClass,
    BacktestEngine,
    Board,
    D,
    DailyBar,
    Instrument,
    MarketDataSnapshot,
    OrderStatus,
    QuantRepository,
    RunConfig,
    SnapshotStore,
    build_buy_and_hold_plan,
    build_controlled_sample_snapshot,
    build_regular_dca_plan,
    render_markdown_report,
    validate_snapshot,
)


def test_snapshot_store_immutability_checksum_and_quality_checks(tmp_path: Path):
    snap = build_controlled_sample_snapshot()
    qc = validate_snapshot(snap)
    assert qc.passed is True
    assert qc.instrument_count == 4
    assert any("保守代理" in n for n in qc.degradation_notes)

    store = SnapshotStore(tmp_path / "snapshots")
    meta = store.save(snap)
    assert meta["snapshot_id"] == snap.snapshot_id
    assert len(meta["checksum"]) == 64

    # Immutability: second save without overwrite fails
    with pytest.raises(FileExistsError):
        store.save(snap)

    # Reload verifies checksum
    loaded, quality = store.load(snap.snapshot_id)
    assert loaded.snapshot_id == snap.snapshot_id
    assert len(loaded.bars) == len(snap.bars)
    assert len(loaded.fund_navs) == len(snap.fund_navs)
    assert quality["passed"] is True

    # Tampering on disk fails checksum check
    p = Path(meta["path"])
    env = json.loads(p.read_text(encoding="utf-8"))
    env["snapshot"]["data_nature"] = "historical"
    p.write_text(json.dumps(env), encoding="utf-8")
    with pytest.raises(ValueError, match="checksum mismatch"):
        store.load(snap.snapshot_id)

    # Quality check catches invalid OHLC and unexplained >50% jump
    bad_inst = Instrument("ASHARE:999999", "999999", "cn", AssetClass.A_SHARE, Board.MAIN)
    bad_snap = MarketDataSnapshot(
        snapshot_id="bad_snap",
        instruments={bad_inst.instrument_id: bad_inst},
        bars={
            (bad_inst.instrument_id, date(2026, 6, 1)): DailyBar(
                bad_inst.instrument_id, date(2026, 6, 1), D("10"), D("9"), D("11"), D("20"), D("10"), D("1000")
            )
        },
    )
    bad_qc = validate_snapshot(bad_snap)
    assert bad_qc.passed is False
    assert any("OHLC range violation" in i for i in bad_qc.issues)
    assert any("Unexplained >50% price jump" in i for i in bad_qc.issues)


def test_controlled_3_asset_buy_and_hold_hand_ledger_reconciliation():
    snap = build_controlled_sample_snapshot()
    qc = validate_snapshot(snap)
    allocs = {
        "ASHARE:000001": D("0.25"),
        "ASHARE:600DEL": D("0.25"),
        "ETF:510300": D("0.25"),
        "FUND:110011A": D("0.25"),
    }
    plan = build_buy_and_hold_plan(snap, allocs, date(2026, 4, 1), date(2026, 6, 30), D("100000"))
    cfg = RunConfig(
        run_name="v01b_bh_3assets",
        start_date=date(2026, 4, 1),
        end_date=date(2026, 6, 30),
        initial_cash=D("100000"),
        degradation_notes=qc.degradation_notes,
    )
    report = BacktestEngine(snap, cfg).run(plan.signals)

    # Hand-ledger verification:
    # 1. ASHARE:000001 on 2026-04-01 @ 10.00, budget 25000 -> 2400 shares (24000 gross + 6.00 comm + 0.24 xfer = 24006.24)
    f_norm = next(f for f in report.fills if f.instrument_id == "ASHARE:000001")
    assert f_norm.shares == D("2400")
    assert f_norm.gross_amount == D("24000.00")
    assert f_norm.commission == D("6.00")
    assert f_norm.transfer_fee == D("0.24")

    # 2. ASHARE:600DEL on 2026-04-01 @ 3.00, budget 25000 -> 8300 shares (24900 gross), liquidated on 2026-05-20 @ 2.00 = 16600.00 cash
    f_del = next(f for f in report.fills if f.instrument_id == "ASHARE:600DEL")
    assert f_del.shares == D("8300")
    liq_entry = next(c for c in report.cash_entries if c.event_key == "ca:ca_delist_20260520")
    assert liq_entry.available_delta == D("16600.00")
    assert liq_entry.withdrawable_delta == D("16600.00")

    # 3. ETF:510300 on 2026-04-01 @ 4.000, budget 25000 -> 6200 shares (24800 gross + 6.20 comm)
    f_etf = next(f for f in report.fills if f.instrument_id == "ETF:510300")
    assert f_etf.shares == D("6200")
    assert f_etf.commission == D("6.20")
    assert f_etf.stamp_duty == D("0")

    # 4. FUND:110011A on 2026-04-01 @ 1.0000, budget 25000 -> 1-discount 0.15% fee: net = 24962.56, fee = 37.44
    assert len(report.fund_applications) == 1
    f_app = report.fund_applications[0]
    assert f_app.gross_amount == D("25000.00")
    assert f_app.fee == D("37.44")
    assert f_app.confirmed_shares == D("24962.56")

    # 5. Deterministic replay
    report2 = BacktestEngine(snap, cfg).run(plan.signals)
    assert report.fingerprint() == report2.fingerprint()


def test_regular_dca_suspended_day_defer_vs_skip_and_xirr():
    snap = build_controlled_sample_snapshot()
    # day_of_month=6 hits suspended day 2026-05-06 on ASHARE:000001!
    plan_defer = build_regular_dca_plan(
        snap, "ASHARE:000001", date(2026, 4, 1), date(2026, 6, 30), D("5000"),
        frequency="monthly", day_of_month=6, on_blocked="defer",
    )
    plan_skip = build_regular_dca_plan(
        snap, "ASHARE:000001", date(2026, 4, 1), date(2026, 6, 30), D("5000"),
        frequency="monthly", day_of_month=6, on_blocked="skip",
    )
    cfg = RunConfig("dca_test", date(2026, 4, 1), date(2026, 6, 30), D("5000"))

    r_defer = BacktestEngine(snap, cfg).run(plan_defer.signals, external_cash_flows=plan_defer.external_cash_flows)
    r_skip = BacktestEngine(snap, cfg).run(plan_skip.signals, external_cash_flows=plan_skip.external_cash_flows)

    # Defer: all 3 months fill (May defers from 2026-05-06 to 2026-05-07)
    assert len(r_defer.fills) == 3
    assert any(f.trade_date == date(2026, 5, 7) for f in r_defer.fills)
    assert r_defer.metrics["xirr_pct"] is not None

    # Skip: May order is rejected due to suspension, leaving only 2 fills and idle cash
    assert len(r_skip.fills) == 2
    assert r_skip.metrics["rejected_order_count"] == 1
    assert any(o.reject_reason == "suspended_or_no_volume" for o in r_skip.orders)
    assert r_skip.metrics["xirr_pct"] is not None


def test_quant_repository_atomic_persistence_idempotency_and_markdown_report(tmp_path: Path):
    snap = build_controlled_sample_snapshot()
    qc = validate_snapshot(snap)
    plan = build_buy_and_hold_plan(snap, {"ETF:510300": D("1.0")}, date(2026, 4, 1), date(2026, 6, 30), D("50000"))
    cfg = RunConfig(
        "repo_test",
        date(2026, 4, 1),
        date(2026, 6, 30),
        D("50000"),
        degradation_notes=qc.degradation_notes,
    )
    report = BacktestEngine(snap, cfg).run(plan.signals)

    repo = QuantRepository(tmp_path / "quant.db")
    try:
        rid1 = repo.save_run(
            report, strategy_name=plan.strategy_name, strategy_params=plan.params, idempotency_key="idem-001"
        )
        rid2 = repo.save_run(
            report, strategy_name=plan.strategy_name, strategy_params=plan.params, idempotency_key="idem-001"
        )
        assert rid1 == rid2
        assert len(repo.list_runs()) == 1

        stored = repo.get_run(rid1)
        assert stored is not None
        assert stored["fingerprint"] == report.fingerprint()
        assert stored["data_nature"] == "synthetic"
        assert len(stored["fills"]) == 1
        assert len(stored["nav_decision"]) == len(report.nav_decision)
        assert len(stored["nav_actual"]) == len(report.nav_actual)

        md = render_markdown_report(report, strategy_name=plan.strategy_name, verification_level="L1")
        assert "合成 / 受控夹具数据" in md
        assert "L1" in md
        assert report.fingerprint()[:16] in md
        assert "XIRR" in md
        assert "数据降级与边界说明" in md
    finally:
        repo.close()


def test_quant_api_end_to_end(tmp_path: Path):
    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, worker=False)
    with TestClient(app) as client:
        # 1. Seeded controlled snapshot is immediately discoverable
        r_snaps = client.get("/api/quant/snapshots")
        assert r_snaps.status_code == 200
        snaps = r_snaps.json()["snapshots"]
        snap_ids = {s["snapshot_id"] for s in snaps}
        assert "v01b_controlled_sample_2026q2" in snap_ids
        snap_id = "v01b_controlled_sample_2026q2"

        # 2. Submit Buy-and-Hold run with idempotency key
        payload = {
            "idempotency_key": "api-bh-001",
            "snapshot_id": snap_id,
            "strategy": "buy_and_hold",
            "start_date": "2026-04-01",
            "end_date": "2026-06-30",
            "initial_cash": "100000",
            "params": {
                "allocations": {
                    "ASHARE:000001": "0.34",
                    "ETF:510300": "0.33",
                    "FUND:110011A": "0.33",
                }
            },
        }
        r_run = client.post("/api/quant/runs", json=payload)
        assert r_run.status_code == 200
        body = r_run.json()
        assert body["ok"] is True
        assert body["idempotent_replay"] is False
        run_id = body["run_id"]
        assert "量化研究复跑报告" in body["markdown_report"]

        # 3. Idempotent replay returns same run_id
        r_dup = client.post("/api/quant/runs", json=payload)
        assert r_dup.status_code == 200
        assert r_dup.json()["idempotent_replay"] is True
        assert r_dup.json()["run_id"] == run_id

        # 4. Query persisted run detail
        r_get = client.get(f"/api/quant/runs/{run_id}")
        assert r_get.status_code == 200
        detail = r_get.json()["run"]
        assert detail["run_id"] == run_id
        assert len(detail["fills"]) == 2  # A-share + ETF
        assert len(detail["fund_applications"]) == 1  # Mutual fund

        # 5. Submit Regular DCA on mutual fund
        r_dca = client.post(
            "/api/quant/runs",
            json={
                "snapshot_id": snap_id,
                "strategy": "regular_dca",
                "start_date": "2026-04-01",
                "end_date": "2026-06-30",
                "initial_cash": "2000",
                "params": {
                    "instrument_id": "FUND:110011A",
                    "amount_per_period": "2000",
                    "frequency": "monthly",
                    "day_of_month": 5,
                    "on_blocked": "defer",
                },
            },
        )
        assert r_dca.status_code == 200
        assert r_dca.json()["metrics"]["fund_app_count"] == 3
