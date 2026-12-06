"""Tests for My Holdings monitoring: CRUD, weighted-avg add/reduce, PnL, Bark alerts, and API."""

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.providers import Bar, Quote
from market_radar.recommend import advise_holding_action, advise_watchlist_action
from market_radar.store import Store


def test_store_holdings_crud_weighted_avg_and_pnl(tmp_path: Path):
    store = Store(tmp_path / "radar.db")
    try:
        # 1. Create holding: 1000 shares @ 4.00
        h = store.create_holding(
            {
                "symbol": "510300",
                "market": "cn",
                "name": "沪深300ETF",
                "shares": 1000,
                "avg_cost": 4.0,
                "buy_date": "2026-06-01",
                "take_profit_pct": 15,
                "stop_loss_pct": 8,
                "trailing_stop_pct": 5,
            }
        )
        assert h["cost_amount"] == 4000.0
        assert h["shares"] == 1000.0

        # 2. Add position: +1000 shares @ 4.40 -> weighted avg cost = 4.20, total shares = 2000
        h2 = store.trade_holding(h["id"], side="buy", shares=1000, price=4.4, note="回调加仓")
        assert h2["shares"] == 2000.0
        assert h2["avg_cost"] == 4.2
        assert h2["cost_amount"] == 8400.0

        # 3. Update quote to 4.62 -> +10% PnL, +840.00 RMB, peak_price = 4.62
        store.update_holding_quote(h["id"], price=4.62, change_pct=1.5, name="沪深300ETF", currency="CNY")
        h3 = store.get_holding(h["id"])
        assert h3["market_value"] == 9240.0
        assert h3["pnl_amount"] == 840.0
        assert h3["pnl_pct"] == 10.0
        assert h3["peak_price"] == 4.62

        # 4. Pullback to 4.389 -> drawdown from peak 4.62 is 5.0%
        store.update_holding_quote(h["id"], price=4.389, change_pct=-5.0, name="沪深300ETF", currency="CNY")
        h4 = store.get_holding(h["id"])
        assert h4["drawdown_from_peak_pct"] == 5.0

        # 5. Reduce position by 500 shares -> 1500 left, avg_cost stays 4.2
        h5 = store.trade_holding(h["id"], side="sell", shares=500, price=4.4, note="减仓")
        assert h5["shares"] == 1500.0
        assert h5["avg_cost"] == 4.2
        assert len(store.list_holding_txns(h["id"])) == 3

        assert store.delete_holding(h["id"]) is True
        assert store.get_holding(h["id"]) is None
    finally:
        store.close()


def test_holdings_alerts_and_api_end_to_end(tmp_path: Path):
    prices = {
        ("510300", "cn"): Quote("510300", "cn", "沪深300ETF", 4.60, 2.0, "CNY"),  # +15% take-profit
        ("600519", "cn"): Quote("600519", "cn", "贵州茅台", 1350.0, -3.0, "CNY"),  # -10% stop-loss
        ("110011", "fund"): Quote("110011", "fund", "易方达优质精选", 2.10, 0.5, "CNY"),  # 10 days held -> fund_7d_free
    }

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return prices[(symbol.upper(), market)]

    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)

    with TestClient(app) as client:
        # Create 3 holdings
        r1 = client.post(
            "/api/holdings",
            json={
                "symbol": "510300",
                "market": "cn",
                "name": "沪深300ETF",
                "shares": 1000,
                "avg_cost": 4.00,
                "take_profit_pct": 15,
                "stop_loss_pct": 8,
            },
        )
        assert r1.status_code == 200
        hid1 = r1.json()["holding"]["id"]

        r2 = client.post(
            "/api/holdings",
            json={
                "symbol": "600519",
                "market": "cn",
                "name": "贵州茅台",
                "shares": 100,
                "avg_cost": 1500.0,
                "stop_loss_pct": 8,
            },
        )
        assert r2.status_code == 200

        buy_10d_ago = (date.today() - timedelta(days=10)).isoformat()
        r3 = client.post(
            "/api/holdings",
            json={
                "symbol": "110011",
                "market": "fund",
                "name": "易方达优质精选",
                "shares": 1000,
                "avg_cost": 2.00,
                "buy_date": buy_10d_ago,
            },
        )
        assert r3.status_code == 200

        # Refresh holdings explicitly
        r_ref = client.post("/api/holdings/refresh")
        assert r_ref.status_code == 200

        # Verify state includes holdings, summary, and alert history for take-profit, stop-loss, and 7d-free
        st = client.get("/api/state").json()
        assert len(st["holdings"]) == 3
        assert st["holdings_summary"]["active_count"] == 3
        assert st["holdings_summary"]["total_value"] is not None

        kinds = {h["kind"] for h in st["history"]}
        assert "持仓止盈" in kinds
        assert "持仓止损" in kinds
        assert "持仓提醒" in kinds

        # Trade endpoint works
        r_tr = client.post(
            f"/api/holdings/{hid1}/trade",
            json={"side": "buy", "shares": 500, "price": 4.60, "note": "顺势加仓"},
        )
        assert r_tr.status_code == 200
        assert r_tr.json()["holding"]["shares"] == 1500.0


def test_buy_sell_action_advisors_and_pushes(tmp_path: Path):
    # 1. Watchlist buy / avoid / watch advice
    w_buy = advise_watchlist_action(10.0, {"rsi14": 24.0, "boll_pct_b": -2.0}, -2.0)
    assert w_buy["action"] == "buy"
    assert w_buy["push_rule"] == "action_buy"

    w_avoid = advise_watchlist_action(92.0, {"rsi14": 78.0, "boll_pct_b": 102.0}, 3.0)
    assert w_avoid["action"] == "avoid"
    assert w_avoid["push_rule"] == "action_avoid"

    # 2. Holding advisor: fund < 7 days lock overrides take-profit sell
    h_fund_new = {
        "market": "fund",
        "avg_cost": 1.0,
        "peak_price": 1.2,
        "pnl_pct": 18.0,
        "take_profit_pct": 15.0,
        "holding_days": 3,
    }
    adv_locked = advise_holding_action(h_fund_new, percentile=85.0, snap={"rsi14": 75.0})
    assert adv_locked["action"] == "hold"
    assert adv_locked["push_rule"] is None
    assert "7天" in adv_locked["label"]

    # 3. Holding advisor: low-zone oversold floating loss -> add-on buy hint
    h_dip = {
        "market": "cn",
        "avg_cost": 4.0,
        "peak_price": 4.0,
        "pnl_pct": -6.0,
        "stop_loss_pct": 12.0,
        "holding_days": 20,
    }
    adv_add = advise_holding_action(h_dip, percentile=15.0, snap={"rsi14": 28.0})
    assert adv_add["action"] == "add"
    assert adv_add["push_rule"] == "advice_low_add"

    # 4. Holding advisor: high-zone overbought profit -> high-sell hint
    h_high = {
        "market": "cn",
        "avg_cost": 4.0,
        "peak_price": 4.5,
        "pnl_pct": 10.0,
        "take_profit_pct": 25.0,
        "holding_days": 30,
    }
    adv_sell = advise_holding_action(h_high, percentile=88.0, snap={"rsi14": 76.0})
    assert adv_sell["action"] == "sell"
    assert adv_sell["push_rule"] == "advice_high_sell"

    # 5. End-to-end refresh triggers watchlist 买入提示 & holding 持仓补仓 pushes
    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(symbol, market, "沪深300ETF", 3.20, -2.5, "CNY", percentile=8.0)

    async def _fake_bars(_client, symbol: str, market: str, days: int = 100):
        # Declining series so RSI is deeply oversold and percentile is low
        out = []
        base = date.today() - timedelta(days=40)
        for i in range(30):
            d = (base + timedelta(days=i)).isoformat()
            px = round(4.50 - i * 0.04, 3)
            out.append(Bar(d, px, px + 0.02, px - 0.02, px, 100000))
        return out

    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, bars_fetcher=_fake_bars, worker=False)
    with TestClient(app) as client:
        client.post("/api/settings", json={"push_action_advice": True})
        client.post("/api/items", json={"symbol": "510300", "market": "cn", "name": "沪深300ETF"})
        client.post(
            "/api/holdings",
            json={
                "symbol": "510300",
                "market": "cn",
                "name": "沪深300ETF",
                "shares": 1000,
                "avg_cost": 3.60,  # at 3.20 -> -11.1% loss
                "stop_loss_pct": 20,  # don't hit hard stop-loss, hit low-zone add-on
            },
        )
        r_ref = client.post("/api/refresh")
        assert r_ref.status_code == 200
        st = client.get("/api/state").json()
        assert st["items"][0]["action_advice"]["action"] == "buy"
        assert st["holdings"][0]["action_advice"]["action"] == "add"
        kinds = {h["kind"] for h in st["history"]}
        assert "买入提示" in kinds
        assert "持仓补仓" in kinds
