from datetime import date, datetime, timedelta
import sqlite3

import pytest
from fastapi.testclient import TestClient

from market_radar.app import create_app
from market_radar.backtest import _pair_test
from market_radar.backup import backup, restore, verify
from market_radar.config import Config
from market_radar.forward import advance
from market_radar.providers import Bar, CN_TZ, Quote
from market_radar.quant.data import SnapshotStore, fetch_and_freeze_real_etf_snapshot
from market_radar.quant.models import Board, D, DailyBar
from market_radar.strategies import normalize_params
from market_radar.tracking import capture, quality, reviews


def bars(prices, start=date(2025, 1, 1)):
    return [Bar((start + timedelta(days=i)).isoformat(), p, p, p, p, 1000) for i, p in enumerate(prices)]


@pytest.fixture
def client(tmp_path):
    async def empty(*args, **kwargs):
        return []
    app = create_app(Config(data_dir=tmp_path), worker=False, bars_fetcher=empty)
    with TestClient(app) as c:
        yield c


def test_portfolio_and_currency_history(client):
    store = client.app.state.store
    h = store.create_holding(dict(symbol="510300", market="cn", shares=100, avg_cost=8, last_price=10))
    store.create_holding(dict(symbol="AAPL", market="us", shares=20, avg_cost=12, last_price=11))
    capture(store, 1, "2025-01-01")
    store.trade_holding(h["id"], side="sell", shares=40, price=11)
    store.update_holding_quote(h["id"], price=12)
    capture(store, 1, "2025-01-02")
    capture(store, 1, "2025-01-02")
    groups = {g["currency"]: g for g in client.get("/api/tracking").json()["portfolio"]}
    assert groups["USD"]["profit"] == -20
    assert groups["CNY"]["realized"] == 120
    assert groups["CNY"]["unrealized"] == 240
    assert groups["CNY"]["change"] == 20
    assert len(groups["CNY"]["series"]) == 2


def test_quality_calendar():
    now = datetime(2026, 12, 7, 11, tzinfo=CN_TZ)
    q = Quote("X", "fund", "", 1, 0, date="2026-12-04")
    assert quality(q, "fund", now) == "ok"
    q.estimated = True
    assert quality(q, "fund", now) == "stale"
    q.date = "2026-12-08"
    assert quality(q, "cn", now) == "future"
    q.price = float("nan")
    assert quality(q, "cn", now) == "error"


@pytest.mark.asyncio
async def test_stale_quote_cannot_trigger(tmp_path):
    async def stale(*args):
        return Quote("510300", "cn", "ETF", 4, 1, date="2026-12-04", source="腾讯")
    app = create_app(Config(data_dir=tmp_path), worker=False, fetcher=stale)
    with TestClient(app) as c:
        app.state.store.create_item(dict(symbol="510300", market="cn", price_above=2))
        result = await app.state.engine.run_cycle(force=True, now_dt=datetime(2026, 12, 7, 11, tzinfo=CN_TZ))
        assert result == dict(checked=1, errors=1, triggered=0)
        assert c.get("/api/tracking").json()["quality"][0]["status"] == "stale"


def test_next_open_and_holdout_costs():
    series = bars([10, 11, 15, 17])
    signals = {"b": [True, False, False, True], "s": [False, True, False, False]}
    result = _pair_test(series, signals, ["b"], ["s"], 0, 0)
    assert result["recent_trades"][0]["entry"] == 11
    assert result["recent_trades"][0]["exit"] == 15
    assert result["closed_trades"] == result["trades"] == 1
    costly = _pair_test(series, signals, ["b"], ["s"], 0.1, 20)
    assert costly["total_return"] < result["total_return"]


def test_forward_no_rewrite_no_cross_user(client):
    store = client.app.state.store
    item = store.create_item(dict(symbol="510300", market="cn"))
    params = normalize_params("ma_cross", {"fast": 2, "slow": 3})
    rule = store.create_rule(item["id"], "ma_cross", params)
    other = store.create_item(dict(symbol="600000", market="cn"), user_id=2)
    foreign = store.create_rule(other["id"], "ma_cross", params)
    assert client.post("/api/tracking/paper", json={"rule_id": foreign["id"]}).status_code == 400
    response = client.post("/api/tracking/paper", json={"rule_id": rule["id"], "fee": 0, "slip": 0})
    assert response.status_code == 200, response.text
    aid = response.json()["id"]
    with store.db:
        store.db.execute("UPDATE paper_accounts SET started='2025-01-03' WHERE id=?", (aid,))
        store.db.execute("INSERT INTO paper_accounts(uid, symbol) VALUES(2,'foreign')")
    a = store.db.execute("SELECT * FROM paper_accounts WHERE id=?", (aid,)).fetchone()
    series = bars([12, 11, 10, 15, 16, 8, 7, 6])
    advance(store.db, a, series[:4])
    advance(store.db, a, series)
    advance(store.db, a, series)
    accounts = client.get("/api/tracking").json()["accounts"]
    assert len(accounts) == 1
    days = accounts[0]["days"]
    assert len(days) == 5
    assert days[0]["pending"] == "buy" and not days[0]["side"]
    assert days[1]["side"] == "buy" and days[1]["price"] == 16
    assert days[3]["side"] == "sell"
    assert not store.list_holdings()
    assert client.post(f"/api/tracking/paper/{aid + 1}/stop").status_code == 404
    assert client.post(f"/api/tracking/paper/{aid}/stop").status_code == 200
    assert client.post("/api/tracking/refresh").status_code == 200
    assert not client.get("/api/tracking").json()["accounts"][0]["active"]


def test_signal_review_completed_days_only(client):
    state = client.app.state
    when = datetime(2025, 1, 22, 12, tzinfo=CN_TZ)
    state.brain_store.save_run(user_id=1, trigger="manual", status="success", model="stub",
        market_view="", risk_level="", suggested_max_position_pct=None, context={}, technical={},
        valuation={}, risk={}, chair={}, final_actions=[dict(symbol="510300", market="cn", action="buy",
            guardrail_status="approved", price_at_signal=22)], guardrail_notes=[], created_at=when.timestamp())
    state.store.upsert_bars("510300", "cn", bars(range(1, 50)))
    def at(days):
        return reviews(state.store, state.brain_store, 1, when + timedelta(days=days))
    assert at(5)["summary"]["5"]["count"] == 0
    assert at(6)["rows"][0]["5"]["change"] == 22.73
    assert at(20)["summary"]["20"]["count"] == 0
    assert at(21)["summary"]["20"]["rule_hits"] == 1
    assert at(21)["summary"]["20"]["hits"] == 1


def test_backup_restore_live_db_and_corruption(client, tmp_path):
    client.app.state.store.create_item(dict(symbol="510300", market="cn"))
    copy = backup(tmp_path, date(2025, 1, 1))
    dest = tmp_path / "recovered"
    restore(copy, dest)
    db = sqlite3.connect(dest / "radar.db")
    assert db.execute("SELECT symbol FROM watchlist").fetchone()[0] == "510300"
    db.close()
    assert len(list((dest / "snapshots").glob("*.json"))) == 3
    with pytest.raises(FileExistsError):
        restore(copy, dest)
    (copy / "quant.db").write_bytes(b"bad")
    with pytest.raises(ValueError):
        verify(copy)


@pytest.mark.asyncio
async def test_immutable_real_snapshots_and_dividends(tmp_path):
    async def fake(client, inst, days):
        return [DailyBar(inst.instrument_id, date(2025, 1, 3), *([D("10")] * 6))]
    store = SnapshotStore(tmp_path)
    args = dict(etf_pool=(("510300", Board.ETF_STOCK),), bars_fetcher=fake,
                dividends=[dict(symbol="510300", ex_date="2025-01-03", cash_per_share="0.1")])
    first = await fetch_and_freeze_real_etf_snapshot(None, store, **args)
    second = await fetch_and_freeze_real_etf_snapshot(None, store, **args)
    assert first["snapshot_id"] != second["snapshot_id"]
    snap, qc = store.load(first["snapshot_id"])
    assert snap.corporate_actions[0].cash_per_share == D("0.1")
    assert qc["checksum"] == first["checksum"]
    with pytest.raises(FileExistsError):
        await fetch_and_freeze_real_etf_snapshot(None, store, snapshot_id=first["snapshot_id"], **args)


def test_rotation_tail(client):
    res = client.post("/api/quant/runs", json=dict(snapshot_id="v02_etf_rotation_sample_2026h1",
        strategy="etf_rotation", start_date="2026-01-05", end_date="2026-06-30",
        params=dict(validate_tail=True)))
    assert res.status_code == 200, res.text
    metrics = res.json()["metrics"]
    assert metrics["holdout_start"] > "2026-04-01"
    assert "holdout_benchmark_pct" in metrics
    assert len(metrics["snapshot_checksum"]) == 64


def test_watch_rule_uses_quant_ledger(client):
    res = client.post("/api/quant/runs", json=dict(snapshot_id="v02_etf_rotation_sample_2026h1",
        strategy="watch_template", start_date="2026-01-05", end_date="2026-06-30",
        params=dict(instrument_id="ETF:510300", template="ma_cross", settings={"fast": 3, "slow": 7})))
    assert res.status_code == 200, res.text
    payload = res.json()
    assert payload["metrics"]["benchmark_nav"]
    assert "excess_return_pct" in payload["metrics"]
    assert payload["verification_level"] == "L2"


def test_t_profit_not_counted_twice_on_sale(client):
    store = client.app.state.store
    h = store.create_holding(dict(symbol="510300", market="cn", shares=100, avg_cost=8, last_price=10))
    store.record_t_trade(h["id"], shares=10, buy_price=9, sell_price=10, fee=1)
    group = client.get("/api/tracking").json()["portfolio"][0]
    assert (group["realized"], group["unrealized"], group["profit"]) == (9, 200, 209)
    store.trade_holding(h["id"], side="sell", shares=100, price=10)
    group = client.get("/api/tracking").json()["portfolio"][0]
    assert (group["realized"], group["unrealized"], group["profit"]) == (209, 0, 209)


def test_intraday_staleness_and_lunch():
    q = Quote("X", "cn", "", 1, 0, date="2026-12-07", quote_time="20261207100500")
    assert quality(q, "cn", datetime(2026, 12, 7, 11, tzinfo=CN_TZ)) == "stale"
    q.quote_time = "2026-12-07T11:30:00+08:00"
    assert quality(q, "cn", datetime(2026, 12, 7, 12, 25, tzinfo=CN_TZ)) == "ok"


@pytest.mark.asyncio
async def test_background_maintenance(client, monkeypatch):
    import asyncio
    from market_radar.forward import maintenance

    async def stop_after_one_tick(seconds):
        assert seconds == 1800
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", stop_after_one_tick)
    with pytest.raises(asyncio.CancelledError):
        await maintenance(client.app)
    status = client.app.state.maintenance
    assert status["failed_users"] == 0
    assert status["backup"]
