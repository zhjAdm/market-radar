"""Tests for My Holdings monitoring: CRUD, weighted-avg add/reduce, PnL, Bark alerts, and API."""

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.providers import Bar, Quote
from market_radar.recommend import (
    advise_holding_action,
    advise_watchlist_action,
    diagnose_losing_holding,
    evaluate_intraday_t,
    simulate_averaging_down,
)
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


def test_loss_diagnosis_and_averaging_down_simulator(tmp_path: Path):
    # 1. -20% loss -> breakeven requires +25.0% gain
    h_base = {
        "market": "cn",
        "shares": 1000.0,
        "avg_cost": 5.0,
        "cost_amount": 5000.0,
        "last_price": 4.0,
        "pnl_pct": -20.0,
        "pnl_amount": -1000.0,
    }
    # High percentile -> avoid_add
    d_high = diagnose_losing_holding(h_base, percentile=78.0, snap={"rsi14": 62.0})
    assert d_high is not None
    assert d_high["breakeven_gain_pct"] == 25.0
    assert d_high["verdict"] == "avoid_add"
    assert len(d_high["presets"]) == 3

    # Low percentile -> staged_add
    d_low = diagnose_losing_holding(h_base, percentile=18.0, snap={"rsi14": 28.0})
    assert d_low["verdict"] == "staged_add"

    # Deep loss >= 25% -> deep_caution
    h_deep = {**h_base, "last_price": 3.5, "pnl_pct": -30.0, "pnl_amount": -1500.0}
    d_deep = diagnose_losing_holding(h_deep, percentile=20.0, snap={"rsi14": 30.0})
    assert d_deep["verdict"] == "deep_caution"
    assert d_deep["severity"] == "重度深套"

    # 2. Forward simulation: add 4000 RMB @ 4.00 (+1000 shares) -> new avg cost = 4.50, new breakeven = +12.5%
    sim_fwd = simulate_averaging_down(
        shares=1000, avg_cost=5.0, current_price=4.0, market="cn", add_amount=4000
    )
    assert sim_fwd["add_shares"] == 1000.0
    assert sim_fwd["new_avg_cost"] == 4.5
    assert sim_fwd["new_breakeven_pct"] == 12.5

    # 3. Reverse simulation: narrow -20% loss down to -10% @ 4.00
    sim_rev = simulate_averaging_down(
        shares=1000, avg_cost=5.0, current_price=4.0, market="fund", target_loss_pct=10.0
    )
    assert sim_rev["mode"] == "reverse"
    assert abs(sim_rev["new_pnl_pct"] - (-10.0)) < 0.05
    assert sim_rev["add_amount"] > 0

    # 4. API end-to-end: /api/holdings/{id}/simulate-add & loss_diagnosis in /api/state
    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(symbol, market, "沪深300ETF", 4.0, -2.0, "CNY", percentile=15.0)

    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        created = client.post(
            "/api/holdings",
            json={"symbol": "510300", "market": "cn", "name": "沪深300ETF", "shares": 1000, "avg_cost": 5.0},
        ).json()["holding"]
        hid = created["id"]

        st = client.get("/api/state").json()
        assert st["holdings"][0]["loss_diagnosis"]["breakeven_gain_pct"] == 25.0

        r_sim = client.post(f"/api/holdings/{hid}/simulate-add", json={"add_amount": 4000})
        assert r_sim.status_code == 200
        assert r_sim.json()["simulation"]["new_avg_cost"] == 4.5

        r_rev = client.post(f"/api/holdings/{hid}/simulate-add", json={"target_loss_pct": 10.0})
        assert r_rev.status_code == 200
        assert r_rev.json()["simulation"]["new_pnl_pct"] > -10.5


def test_fund_multi_buy_fifo_7day_lots_and_advice(tmp_path: Path):
    store = Store(tmp_path / "fund_lots.db")
    try:
        d_old = (date.today() - timedelta(days=12)).isoformat()
        d_new = (date.today() - timedelta(days=2)).isoformat()

        # Batch 1: 5000 shares bought 12 days ago (free of 1.5% penalty!)
        h = store.create_holding(
            {
                "symbol": "020603",
                "market": "fund",
                "name": "测试混合A",
                "shares": 5000,
                "avg_cost": 1.00,
                "buy_date": d_old,
                "take_profit_pct": 15,
            }
        )
        # Batch 2: add 3000 shares bought 2 days ago (still locked for 5 more days!)
        h2 = store.trade_holding(h["id"], side="buy", shares=3000, price=1.10, txn_date=d_new, note="加仓")
        fl = h2["fund_lots"]
        assert fl["free_shares"] == 5000.0
        assert fl["locked_shares"] == 3000.0
        assert fl["any_free"] is True
        assert fl["all_free"] is False
        assert fl["next_unlock_days"] == 5
        assert len(fl["lots"]) == 2

        # When take-profit hits (+18%), advisor recommends selling ONLY the 5000 penalty-free shares first!
        store.update_holding_quote(h["id"], price=1.23, change_pct=1.5, name="测试混合A", currency="CNY")
        h3 = store.get_holding(h["id"])
        adv = advise_holding_action(h3)
        assert adv["action"] == "sell"
        assert "5000.00" in adv["label"]
        assert "3000.00" in adv["reason"]

        # Partial redeem 2000 shares consumes from oldest FIFO lot -> 3000 free left, 3000 locked left
        h4 = store.trade_holding(h["id"], side="sell", shares=2000, price=1.23, note="止盈部分")
        assert h4["fund_lots"]["free_shares"] == 3000.0
        assert h4["fund_lots"]["locked_shares"] == 3000.0

        # Redeem remaining 3000 free shares -> 0 free left, 3000 locked left (all locked now!)
        h5 = store.trade_holding(h["id"], side="sell", shares=3000, price=1.23, note="卖完免罚份额")
        assert h5["fund_lots"]["free_shares"] == 0.0
        assert h5["fund_lots"]["locked_shares"] == 3000.0
        adv_after = advise_holding_action(h5)
        assert adv_after["action"] == "hold"
        assert "7天" in adv_after["label"]
    finally:
        store.close()


def test_fund_conversion_atomic_fifo_and_api(tmp_path: Path):
    cfg = Config(data_dir=tmp_path / "data", admin_password="", session_secret="test-secret")

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(symbol, market, f"基金{symbol}", 1.20, 0.5, "CNY")

    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        old_day = (date.today() - timedelta(days=10)).isoformat()
        created = client.post(
            "/api/holdings",
            json={
                "symbol": "020603",
                "market": "fund",
                "name": "源基金A",
                "shares": 5000,
                "avg_cost": 1.00,
                "buy_date": old_day,
            },
        ).json()["holding"]
        hid = created["id"]

        # 1. Partial conversion: 3000 shares @ 1.20 (gross 3600, fee 10 -> net 3590) -> 004672 @ 1.10 = 3263.64 shares
        r1 = client.post(
            f"/api/holdings/{hid}/convert",
            json={
                "to_symbol": "004672",
                "to_name": "短债基金B",
                "convert_shares": 3000,
                "from_nav": 1.20,
                "to_nav": 1.10,
                "fee": 10.0,
                "note": "部分避险切短债",
            },
        )
        assert r1.status_code == 200
        c1 = r1.json()["conversion"]
        assert c1["gross_amount"] == 3600.0
        assert c1["net_amount"] == 3590.0
        assert c1["to_shares"] == 3263.64
        assert c1["penalty_shares"] == 0.0
        assert c1["from_holding"]["shares"] == 2000.0
        assert c1["to_holding"]["symbol"] == "004672"
        assert c1["to_holding"]["shares"] == 3263.64
        # Target fund starts a fresh 7-day FIFO clock today!
        assert c1["to_holding"]["fund_lots"]["free_shares"] == 0.0
        assert c1["to_holding"]["fund_lots"]["locked_shares"] == 3263.64

        # 2. Full remaining conversion (2000 shares) into same target 004672 -> merges & closes source
        r2 = client.post(
            f"/api/holdings/{hid}/convert",
            json={
                "to_symbol": "004672",
                "convert_shares": 2000,
                "from_nav": 1.20,
                "to_nav": 1.20,
                "fee": 0,
            },
        )
        assert r2.status_code == 200
        c2 = r2.json()["conversion"]
        assert c2["from_holding"]["shares"] == 0.0
        assert c2["from_holding"]["enabled"] == 0
        assert c2["to_holding"]["shares"] == 5263.64


def test_market_specific_recovery_strategies_and_fund_fee(tmp_path: Path):
    # 1. Off-exchange mutual fund with partial 7-day lock -> fund profile & FIFO-aware plans
    h_fund_partial = {
        "market": "fund",
        "shares": 4000.0,
        "avg_cost": 1.25,
        "cost_amount": 5000.0,
        "last_price": 1.00,
        "pnl_pct": -20.0,
        "pnl_amount": -1000.0,
        "fund_lots": {
            "free_shares": 2500.0,
            "locked_shares": 1500.0,
            "next_unlock_date": "2026-12-12",
            "next_unlock_days": 5,
        },
    }
    d_fund = diagnose_losing_holding(h_fund_partial, percentile=20.0, snap={"rsi14": 30.0})
    assert d_fund is not None
    assert d_fund["strategy_profile"] == "fund"
    assert "公募基金" in d_fund["profile_label"]
    plan_keys = [p["key"] for p in d_fund["recovery_plans"]]
    assert set(plan_keys) == {"fund_smart_dca", "fund_rebound_convert", "fund_wide_swing", "fund_guard_check"}
    # Optimal plan for low-valuation fund loss is fund_smart_dca and is ordered first
    assert d_fund["best_plan"]["key"] == "fund_smart_dca"
    assert d_fund["best_plan"]["short_title"] == "低位阶梯定投"
    assert d_fund["best_plan"]["why_best"]
    assert d_fund["recovery_plans"][0]["key"] == "fund_smart_dca"
    assert d_fund["recovery_plans"][0]["is_best"] is True
    assert sum(1 for p in d_fund["recovery_plans"] if p["is_best"]) == 1
    assert any("免罚可赎 2500 份" in r for r in d_fund["reasons"])
    # Plan fund_rebound_convert mentions free shares & locked shares & fund conversion
    p_conv = next(p for p in d_fund["recovery_plans"] if p["key"] == "fund_rebound_convert")
    assert "2500" in p_conv["steps"]
    assert "1500" in p_conv["steps"]
    assert "基金转换" in p_conv["steps"]

    # 2. Mutual fund with ALL shares < 7 days at high valuation -> optimal is fund_guard_check (do not redeem!)
    h_fund_locked = {
        **h_fund_partial,
        "fund_lots": {
            "free_shares": 0.0,
            "locked_shares": 4000.0,
            "next_unlock_date": "2026-12-12",
            "next_unlock_days": 5,
        },
    }
    d_locked = diagnose_losing_holding(h_fund_locked, percentile=75.0, snap={"rsi14": 65.0})
    assert d_locked["strategy_profile"] == "fund"
    assert d_locked["best_plan"]["key"] == "fund_guard_check"
    assert "1.5%" in d_locked["best_plan"]["why_best"]
    assert any("全部份额未满7天" in r for r in d_locked["reasons"])
    p_locked_conv = next(p for p in d_locked["recovery_plans"] if p["key"] == "fund_rebound_convert")
    p_locked_swing = next(p for p in d_locked["recovery_plans"] if p["key"] == "fund_wide_swing")
    assert "1.5%" in p_locked_conv["steps"]
    assert p_locked_swing["recommended"] is False

    # 3. Overseas (US / HK) -> T+0 + no daily limit hard-stop profile
    h_us = {
        "market": "us",
        "shares": 100.0,
        "avg_cost": 100.0,
        "cost_amount": 10000.0,
        "last_price": 80.0,
        "pnl_pct": -20.0,
        "pnl_amount": -2000.0,
    }
    d_us = diagnose_losing_holding(h_us, percentile=50.0, snap={"rsi14": 45.0})
    assert d_us["strategy_profile"] == "overseas"
    assert set(p["key"] for p in d_us["recovery_plans"]) == {
        "overseas_t0_swing",
        "rebound_switch",
        "staged_avg",
        "overseas_hard_stop",
    }
    assert d_us["best_plan"]["key"] == "overseas_t0_swing"
    p_us_stop = next(p for p in d_us["recovery_plans"] if p["key"] == "overseas_hard_stop")
    assert p_us_stop["recommended"] is True

    # Deep US loss >= 25% -> optimal is overseas_hard_stop
    h_us_deep = {**h_us, "last_price": 70.0, "pnl_pct": -30.0, "pnl_amount": -3000.0}
    d_us_deep = diagnose_losing_holding(h_us_deep, percentile=40.0, snap={"rsi14": 40.0})
    assert d_us_deep["best_plan"]["key"] == "overseas_hard_stop"

    # 4. Fund subscription fee simulation (forward & reverse)
    sim_fee_fwd = simulate_averaging_down(
        shares=4000.0,
        avg_cost=1.25,
        current_price=1.00,
        market="fund",
        add_amount=1000.0,
        fee_rate_pct=0.15,
    )
    assert sim_fee_fwd["fee_rate_pct"] == 0.15
    assert sim_fee_fwd["fee_amount"] == 1.5
    assert sim_fee_fwd["add_shares"] == 998.5
    assert sim_fee_fwd["new_avg_cost"] > 1.2

    sim_fee_rev = simulate_averaging_down(
        shares=4000.0,
        avg_cost=1.25,
        current_price=1.00,
        market="fund",
        target_loss_pct=10.0,
        fee_rate_pct=0.15,
    )
    assert sim_fee_rev["mode"] == "reverse"
    assert sim_fee_rev["fee_amount"] > 0
    assert abs(sim_fee_rev["new_pnl_pct"] - (-10.0)) < 0.05

    # 5. API end-to-end: fund holding simulate-add with fee_rate_pct
    async def _fake_fund_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(symbol, market, "测试混合A", 1.00, -1.5, "CNY", percentile=22.0)

    cfg = Config(data_dir=tmp_path / "data_fund", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fund_fetcher, worker=False)
    with TestClient(app) as client:
        old_day = (date.today() - timedelta(days=10)).isoformat()
        created = client.post(
            "/api/holdings",
            json={
                "symbol": "020603",
                "market": "fund",
                "name": "测试混合A",
                "shares": 4000,
                "avg_cost": 1.25,
                "buy_date": old_day,
            },
        ).json()["holding"]
        hid = created["id"]

        st = client.get("/api/state").json()
        ld = st["holdings"][0]["loss_diagnosis"]
        assert ld["strategy_profile"] == "fund"
        assert ld["recovery_plans"][0]["key"] == "fund_smart_dca"

        r_sim = client.post(
            f"/api/holdings/{hid}/simulate-add",
            json={"add_amount": 1000, "fee_rate_pct": 0.15},
        )
        assert r_sim.status_code == 200
        sim = r_sim.json()["simulation"]
        assert sim["fee_amount"] == 1.5
        assert sim["add_shares"] == 998.5


def test_adopt_recovery_plan_progress_and_milestone_alerts(tmp_path: Path):
    price_box = {"px": 1.00}

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(symbol, market, "测试指数基", price_box["px"], -1.5, "CNY", percentile=20.0)

    cfg = Config(data_dir=tmp_path / "data_rp", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        old_day = (date.today() - timedelta(days=15)).isoformat()
        created = client.post(
            "/api/holdings",
            json={
                "symbol": "020603",
                "market": "fund",
                "name": "测试指数基",
                "shares": 4000,
                "avg_cost": 1.25,
                "buy_date": old_day,
            },
        ).json()["holding"]
        hid = created["id"]

        # 1. Adopt fund_smart_dca at price 1.00 (-20% loss) -> 3 buy steps (0.95, 0.90, 0.85)
        r_adopt = client.post(f"/api/holdings/{hid}/recovery-plan", json={"plan_key": "fund_smart_dca"})
        assert r_adopt.status_code == 200
        h_adopted = r_adopt.json()["holding"]
        assert h_adopted["recovery_plan"]["plan_key"] == "fund_smart_dca"
        assert len(h_adopted["recovery_plan"]["steps"]) == 3
        prog = h_adopted["recovery_progress"]
        assert prog["status"] == "tracking"
        assert prog["done_steps"] == 0
        assert prog["total_steps"] == 3

        # 2. Price drops to 0.94 -> hits s1 (<= 0.95) -> refresh triggers "回本买点" alert
        price_box["px"] = 0.94
        r_ref1 = client.post("/api/holdings/refresh")
        assert r_ref1.status_code == 200
        h_hit = r_ref1.json()["holdings"][0]
        assert h_hit["recovery_progress"]["status"] == "triggered"
        assert h_hit["recovery_progress"]["triggered_steps"][0]["id"] == "s1"

        hist1 = client.get("/api/state").json()["history"]
        assert any(e["kind"] == "回本买点" and "第1笔低位定投" in e["title"] for e in hist1)

        # 3. Mark s1 as completed -> progress updates to 1/3
        r_step = client.post(
            f"/api/holdings/{hid}/recovery-plan/step",
            json={"step_id": "s1", "done": True},
        )
        assert r_step.status_code == 200
        prog2 = r_step.json()["holding"]["recovery_progress"]
        assert prog2["done_steps"] == 1
        assert prog2["status"] == "tracking"

        # 4. Price rebounds to 1.26 (>= avg_cost 1.25) -> recovered & fires "回本达成" alert
        price_box["px"] = 1.26
        r_ref2 = client.post("/api/holdings/refresh")
        assert r_ref2.status_code == 200
        h_rec = r_ref2.json()["holdings"][0]
        assert h_rec["recovery_progress"]["status"] == "recovered"
        assert h_rec["recovery_progress"]["breakeven_progress_pct"] == 100.0
        hist2 = client.get("/api/state").json()["history"]
        assert any(e["kind"] == "回本达成" for e in hist2)

        # 5. Clear recovery plan
        r_del = client.delete(f"/api/holdings/{hid}/recovery-plan")
        assert r_del.status_code == 200
        assert r_del.json()["holdings"][0]["recovery_plan"] is None

        # 6. Fund locked < 7 days + rebound_convert hit -> blocked_7d instead of triggered
        recent_day = (date.today() - timedelta(days=2)).isoformat()
        price_box["px"] = 1.00
        h_lock = client.post(
            "/api/holdings",
            json={
                "symbol": "005827",
                "market": "fund",
                "name": "锁定测试基",
                "shares": 2000,
                "avg_cost": 1.20,
                "buy_date": recent_day,
            },
        ).json()["holding"]
        lid = h_lock["id"]
        client.post(f"/api/holdings/{lid}/recovery-plan", json={"plan_key": "fund_rebound_convert"})
        price_box["px"] = 1.12  # +12%, hits +10% target (1.10) but still < 7 days!
        r_ref3 = client.post("/api/holdings/refresh")
        h_lock_after = next(x for x in r_ref3.json()["holdings"] if x["id"] == lid)
        assert h_lock_after["recovery_progress"]["status"] == "blocked_7d"
        assert len(h_lock_after["recovery_progress"]["triggered_steps"]) == 0
        assert len(h_lock_after["recovery_progress"]["blocked_steps"]) == 1


def test_merge_multiple_simultaneous_alerts_into_single_push(tmp_path: Path):
    prices = {
        "510300": (3.80, 0.0, 50.0),
        "512890": (1.02, 0.2, 50.0),
        "601939": (12.40, -0.5, 50.0),
    }

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        px, chg, pct = prices[symbol]
        names = {"510300": "沪深300ETF", "512890": "红利低波ETF", "601939": "建设银行"}
        return Quote(symbol, market, names[symbol], px, chg, "CNY", percentile=pct)

    cfg = Config(data_dir=tmp_path / "data_merge", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    sent_pushes: list[dict] = []

    async def _fake_deliver(settings, *, title, body, group, level="active"):
        sent_pushes.append({"title": title, "body": body, "group": group, "level": level})
        return True, ""

    with TestClient(app) as client:
        app.state.engine._deliver = _fake_deliver
        # 1 watchlist item + 2 holdings created at neutral prices (no alert on creation)
        client.post(
            "/api/items",
            json={"symbol": "510300", "market": "cn", "name": "沪深300ETF", "price_below": 3.60},
        )
        client.post(
            "/api/holdings",
            json={
                "symbol": "512890",
                "market": "cn",
                "name": "红利低波ETF",
                "shares": 1000,
                "avg_cost": 1.00,
                "take_profit_pct": 15.0,
            },
        )
        client.post(
            "/api/holdings",
            json={
                "symbol": "601939",
                "market": "cn",
                "name": "建设银行",
                "shares": 500,
                "avg_cost": 12.50,
                "stop_loss_pct": 10.0,
            },
        )

        # Now move all 3 prices to trigger simultaneously in one poll cycle
        prices["510300"] = (3.50, -3.5, 15.0)   # price_below
        prices["512890"] = (1.30, 2.5, 85.0)    # take_profit (+30%)
        prices["601939"] = (10.00, -4.0, 50.0)  # stop_loss (-20%)
        sent_pushes.clear()
        r = client.post("/api/refresh")
        assert r.status_code == 200
        assert r.json()["triggered"] >= 3

        # All simultaneous alerts for the same user MUST be merged into 1 single Bark push!
        assert len(sent_pushes) == 1
        merged = sent_pushes[0]
        assert "合并提醒" in merged["title"]
        assert "1." in merged["body"] and "2." in merged["body"] and "3." in merged["body"]
        assert "沪深300ETF" in merged["body"]
        assert "红利低波ETF" in merged["body"]
        assert "建设银行" in merged["body"]

        # Individual alert history records are still preserved for filtering in UI
        hist = client.get("/api/state").json()["history"]
        assert len(hist) >= 3

        # Second refresh immediately after -> cooldown prevents re-sending
        sent_pushes.clear()
        r2 = client.post("/api/refresh")
        assert r2.status_code == 200
        assert len(sent_pushes) == 0


def test_intraday_t_radar_rules_and_alerts(tmp_path: Path):
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    cst = _tz(_td(hours=8))
    morning_dt = _dt(2026, 12, 8, 10, 15, tzinfo=cst)
    late_dt = _dt(2026, 12, 8, 14, 40, tzinfo=cst)

    # 1. Mutual funds -> always None
    assert evaluate_intraday_t(market="fund", last_price=1.2, snap={"intraday_vwap": 1.25}) is None

    # 2. Low-volatility stock (ATR < 1.5%) -> unsuitable
    r_low_vol = evaluate_intraday_t(
        market="cn",
        last_price=9.70,
        snap={"atr_pct": 1.1, "trend": "震荡", "intraday_vwap": 10.00},
        has_position=True,
        shares=500,
        now_dt=morning_dt,
    )
    assert r_low_vol["suitability"] == "low_vol"
    assert r_low_vol["signal"] == "unsuitable"
    assert r_low_vol["push_rule"] is None

    # 3. Good volatility (ATR 3.0% -> band 1.8%), dip to 9.78 (-2.2% vs VWAP 10.00) -> t_buy in morning
    snap_ok = {"atr_pct": 3.0, "trend": "震荡", "intraday_vwap": 10.00, "pivot_s1": 9.80, "pivot_r1": 10.20}
    r_buy = evaluate_intraday_t(
        market="cn", last_price=9.78, snap=snap_ok, has_position=True, shares=500, now_dt=morning_dt
    )
    assert r_buy["signal"] == "t_buy"
    assert r_buy["push_rule"] == "intraday_t_buy"
    assert r_buy["t_buy_price"] == 9.82
    assert r_buy["t_sell_price"] == 10.18
    assert r_buy["t_buy_low"] == 9.73
    assert r_buy["t_buy_high"] == 9.82
    assert r_buy["t_sell_low"] == 10.18
    assert r_buy["t_sell_high"] == 10.27
    assert r_buy["t_buy_range"] == "9.73~9.82"
    assert r_buy["t_sell_range"] == "10.18~10.27"
    assert r_buy["t_buyback_target"] == 10.0
    assert r_buy["t_sell_target"] == 9.956
    assert "买入区间 9.73~9.82" in r_buy["reason"]
    assert "卖出区间 10.18~10.27" in r_buy["reason"]
    assert "接回目标价 10.0" in r_buy["reason"]

    # 4. Same dip after 14:30 CST for A-share -> late_skip (no positive-T buy push)
    r_late = evaluate_intraday_t(
        market="cn", last_price=9.78, snap=snap_ok, has_position=True, shares=500, now_dt=late_dt
    )
    assert r_late["signal"] == "late_skip"
    assert r_late["push_rule"] is None

    # 5. Bearish trend -> dip is avoid_knife, spike is t_sell (reverse T)
    snap_bear = {**snap_ok, "trend": "空头"}
    r_knife = evaluate_intraday_t(
        market="cn", last_price=9.75, snap=snap_bear, has_position=True, shares=500, now_dt=morning_dt
    )
    assert r_knife["suitability"] == "reverse_only"
    assert r_knife["signal"] == "avoid_knife"
    assert r_knife["push_rule"] is None

    r_sell = evaluate_intraday_t(
        market="cn", last_price=10.25, snap=snap_bear, has_position=True, shares=500, now_dt=morning_dt
    )
    assert r_sell["signal"] == "t_sell"
    assert r_sell["push_rule"] == "intraday_t_sell"
    assert r_sell["t_buyback_target"] == 10.066
    assert "卖出区间 10.18~10.27" in r_sell["reason"]
    assert "买入区间 9.73~9.82" in r_sell["reason"]
    assert "接回目标价 10.066" in r_sell["reason"]

    # 6. End-to-end API + holding refresh triggers "日内做T" alert
    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(
            symbol,
            market,
            "宁德时代",
            price=206.0,
            change_pct=3.0,
            currency="CNY",
            date="2026-12-08",
            day_open=200.0,
            day_high=207.0,
            day_low=199.0,
            prev_close=200.0,
            vwap=200.5,
        )

    cfg = Config(data_dir=tmp_path / "data_t", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        client.post(
            "/api/holdings",
            json={"symbol": "300750", "market": "cn", "name": "宁德时代", "shares": 500, "avg_cost": 202.0},
        )
        st = client.get("/api/state").json()
        it = st["holdings"][0]["intraday_t"]
        assert it is not None
        assert it["signal"] == "t_sell"
        assert it["anchor_source"] == "分时均价"
        assert it["t_buy_range"]
        assert it["t_sell_range"]
        t_events = [e for e in st["history"] if e["kind"] == "日内做T"]
        assert t_events
        assert f"买入区间：{it['t_buy_range']}" in t_events[0]["body"]
        assert f"卖出区间：{it['t_sell_range']}" in t_events[0]["body"]
        assert f"接回目标价：{it['t_buyback_target']}" in t_events[0]["body"]


def test_live_quote_endpoint_and_t_trade_ledger(tmp_path: Path):
    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(
            symbol,
            market,
            "建设银行",
            price=12.30,
            change_pct=1.65,
            currency="CNY",
            date="2026-12-08",
            day_open=12.10,
            day_high=12.40,
            day_low=12.00,
            prev_close=12.10,
            vwap=12.20,
        )

    cfg = Config(data_dir=tmp_path / "data_live_t", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        # 1. Live quote lookup endpoint
        rq = client.get("/api/live-quote?symbol=601939&market=cn")
        assert rq.status_code == 200
        q = rq.json()["quote"]
        assert q["price"] == 12.30
        assert q["vwap"] == 12.20
        assert q["amplitude_pct"] == round((12.40 - 12.00) / 12.10 * 100.0, 2)
        assert rq.json()["intraday_t"] is not None

        # 2. Record T-trade on CN holding -> lowers avg_cost, keeps shares unchanged
        h = client.post(
            "/api/holdings",
            json={"symbol": "601939", "market": "cn", "name": "建设银行", "shares": 1000, "avg_cost": 12.50},
        ).json()["holding"]
        hid = h["id"]

        # Positive T: 400 shares bought @ 12.00, sold @ 12.50, fee 5.0 -> net profit = +195.0, cost_drop = 0.195
        rt = client.post(
            f"/api/holdings/{hid}/t-trade",
            json={
                "direction": "positive",
                "shares": 400,
                "buy_price": 12.00,
                "sell_price": 12.50,
                "fee": 5.0,
                "note": "早盘低吸午盘高抛",
            },
        )
        assert rt.status_code == 200
        t_rec = rt.json()["t_trade"]
        assert t_rec["net_profit"] == 195.0
        assert t_rec["cost_drop"] == 0.195
        assert t_rec["old_avg_cost"] == 12.5
        assert t_rec["new_avg_cost"] == 12.305

        h_after = rt.json()["holding"]
        assert h_after["shares"] == 1000.0
        assert h_after["avg_cost"] == 12.305
        assert h_after["t_summary"]["count"] == 1
        assert h_after["t_summary"]["win_count"] == 1
        assert h_after["t_summary"]["total_profit"] == 195.0

        # 3. List T-trades history & delete mistakenly entered T-trade -> restores avg_cost
        rlist = client.get(f"/api/holdings/{hid}/t-trades")
        assert rlist.status_code == 200
        assert len(rlist.json()["t_trades"]) == 1
        t_id = rlist.json()["t_trades"][0]["id"]

        r_del_t = client.delete(f"/api/holdings/{hid}/t-trades/{t_id}")
        assert r_del_t.status_code == 200
        assert r_del_t.json()["holding"]["avg_cost"] == 12.5
        assert r_del_t.json()["holding"]["t_summary"] is None

        # 4. Add a duplicate buy txn, then delete it -> shares & avg_cost recompute cleanly
        client.post(
            f"/api/holdings/{hid}/trade",
            json={"side": "buy", "shares": 500, "price": 10.0, "note": "误填重复加仓"},
        )
        txns = client.get(f"/api/holdings/{hid}/txns").json()["txns"]
        wrong_txn = next(x for x in txns if x["note"] == "误填重复加仓")
        r_del_txn = client.delete(f"/api/holdings/{hid}/txns/{wrong_txn['id']}")
        assert r_del_txn.status_code == 200
        h_restored = r_del_txn.json()["holding"]
        assert h_restored["shares"] == 1000.0
        assert h_restored["avg_cost"] == 12.5

        # 5. Fund holding rejects T-trade
        hf = client.post(
            "/api/holdings",
            json={"symbol": "006479", "market": "fund", "name": "纳指联接", "shares": 100, "avg_cost": 8.0},
        ).json()["holding"]
        rf = client.post(
            f"/api/holdings/{hf['id']}/t-trade",
            json={"shares": 50, "buy_price": 7.5, "sell_price": 7.8},
        )
        assert rf.status_code == 400


def test_open_half_t_trade_target_alert_and_close(tmp_path: Path):
    px_box = {"px": 12.40}

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(
            symbol,
            market,
            "建设银行",
            price=px_box["px"],
            change_pct=0.5,
            currency="CNY",
            date="2026-12-08",
            day_open=12.30,
            day_high=12.50,
            day_low=11.90,
            prev_close=12.30,
            vwap=12.25,
        )

    import httpx

    cfg = Config(data_dir=tmp_path / "data_open_t", admin_password="", session_secret="test-secret")
    offline_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _req: httpx.Response(503)))
    app = create_app(cfg, http_client=offline_client, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        h = client.post(
            "/api/holdings",
            json={"symbol": "601939", "market": "cn", "name": "建设银行", "shares": 1000, "avg_cost": 12.50},
        ).json()["holding"]
        hid = h["id"]

        # 1. Open reverse-T: sold 400 shares @ 12.40, target buy-back <= 12.00
        ro = client.post(
            f"/api/holdings/{hid}/t-trade/open",
            json={
                "direction": "reverse",
                "shares": 400,
                "entry_price": 12.40,
                "target_price": 12.00,
                "note": "反T先卖等回落接回",
            },
        )
        assert ro.status_code == 200
        open_id = ro.json()["t_trade"]["id"]
        # avg_cost unchanged while open
        assert ro.json()["holding"]["avg_cost"] == 12.50
        assert ro.json()["holding"]["open_t_status"][0]["status"] == "waiting"

        # 2. Price drops to 11.95 (<= 12.00) -> refresh triggers "做T接回" alert!
        px_box["px"] = 11.95
        r_ref = client.post("/api/holdings/refresh")
        assert r_ref.status_code == 200
        h_hit = r_ref.json()["holdings"][0]
        assert h_hit["open_t_status"][0]["hit"] is True
        assert h_hit["open_t_status"][0]["label"] == "🟢 反T接回买点到达"

        hist = client.get("/api/state").json()["history"]
        assert any(e["kind"] == "做T接回" and "反T接回买点到达" in e["title"] for e in hist)

        # 3. Close reverse-T @ 11.95 with fee 4.0 -> net profit = (12.40 - 11.95)*400 - 4 = 176.0 -> avg_cost = 12.324
        rc = client.post(
            f"/api/holdings/{hid}/t-trades/{open_id}/close",
            json={"close_price": 11.95, "fee": 4.0},
        )
        assert rc.status_code == 200
        assert rc.json()["t_trade"]["net_profit"] == 176.0
        assert rc.json()["holding"]["avg_cost"] == 12.324
        assert rc.json()["holding"]["open_t_status"] == []
        assert rc.json()["holding"]["t_summary"]["count"] == 1

        # 4. Seed bars and verify holding sparkline & /api/intraday-chart daily fallback
        app.state.store.upsert_bars(
            "601939",
            "cn",
            [
                Bar("2026-12-04", 12.0, 12.2, 11.9, 12.1, 1000),
                Bar("2026-12-05", 12.1, 12.4, 12.0, 12.3, 1200),
                Bar("2026-12-08", 12.3, 12.5, 11.9, 11.95, 1500),
            ],
        )
        st2 = client.get("/api/state").json()
        assert len(st2["holdings"][0]["sparkline"]) >= 3

        r_ch = client.get("/api/intraday-chart?symbol=601939&market=cn")
        assert r_ch.status_code == 200
        assert r_ch.json()["ok"] is True
        assert len(r_ch.json()["points"]) >= 3

        # 5. Open another reverse-T (300 shares) and convert it to a formal sell txn instead of buying back
        ro2 = client.post(
            f"/api/holdings/{hid}/t-trade/open",
            json={"direction": "reverse", "shares": 300, "entry_price": 12.20, "target_price": 11.80},
        )
        assert ro2.status_code == 200
        open_id2 = ro2.json()["t_trade"]["id"]
        r_conv = client.post(f"/api/holdings/{hid}/t-trades/{open_id2}/to-txn")
        assert r_conv.status_code == 200
        assert r_conv.json()["side"] == "sell"
        assert r_conv.json()["holding"]["shares"] == 700.0
        assert r_conv.json()["holding"]["open_t_status"] == []


def test_intraday_t_combines_open_t_and_trade_history(tmp_path: Path):
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td

    cst = _tz(_td(hours=8))
    morning_dt = _dt(2026, 12, 10, 10, 30, tzinfo=cst)
    snap_ok = {"atr_pct": 3.0, "trend": "震荡", "intraday_vwap": 10.00, "pivot_s1": 9.80, "pivot_r1": 10.20}

    # 1. Open reverse T (sold 400 @ 10.20, target <= 9.65): dip to 9.78 should suggest buyback, NOT new positive T
    open_rev = [{"id": 1, "direction": "reverse", "shares": 400, "sell_price": 10.20, "buy_price": 0.0, "target_price": 9.65, "trade_date": "2026-12-10"}]
    r_rev_watch = evaluate_intraday_t(
        market="cn", last_price=9.78, snap=snap_ok, has_position=True, shares=1000, now_dt=morning_dt,
        open_t_trades=open_rev,
    )
    assert r_rev_watch["signal"] == "t_buyback"
    assert r_rev_watch["push_rule"] == "intraday_t_buyback"
    assert "在途反T" in r_rev_watch["reason"]
    assert "勿重复另开正T" in r_rev_watch["reason"]
    assert r_rev_watch["t_context"]["available_t_shares"] == 600.0

    # 2. Open reverse T already hit (price 9.60 <= target 9.65): suppress duplicate intraday_t push_rule
    r_rev_hit = evaluate_intraday_t(
        market="cn", last_price=9.60, snap=snap_ok, has_position=True, shares=1000, now_dt=morning_dt,
        open_t_trades=open_rev,
    )
    assert r_rev_hit["signal"] == "t_buyback"
    assert r_rev_hit["push_rule"] is None

    # 3. Open positive T (bought 400 @ 9.75, target >= 10.40):
    #    - rally to 10.25 suggests taking profit on open positive T, NOT opening a reverse T
    #    - dip to 9.70 blocks duplicate positive T buy
    open_pos = [{"id": 2, "direction": "positive", "shares": 400, "buy_price": 9.75, "sell_price": 0.0, "target_price": 10.40, "trade_date": "2026-12-10"}]
    r_pos_tp = evaluate_intraday_t(
        market="cn", last_price=10.25, snap=snap_ok, has_position=True, shares=1000, now_dt=morning_dt,
        open_t_trades=open_pos,
    )
    assert r_pos_tp["signal"] == "t_take_profit"
    assert r_pos_tp["push_rule"] == "intraday_t_take_profit"
    assert "在途正T" in r_pos_tp["reason"]
    assert "而非另开反T" in r_pos_tp["reason"]

    r_pos_dip = evaluate_intraday_t(
        market="cn", last_price=9.70, snap=snap_ok, has_position=True, shares=1000, now_dt=morning_dt,
        open_t_trades=open_pos,
    )
    assert r_pos_dip["signal"] == "t_hold_open"
    assert r_pos_dip["push_rule"] is None

    # 4. A-share T+1 quota exhausted by today's closed T + today's buy-add -> block new T push
    r_quota = evaluate_intraday_t(
        market="cn",
        last_price=10.25,
        snap=snap_ok,
        has_position=True,
        shares=500,
        now_dt=morning_dt,
        recent_t_trades=[{"direction": "reverse", "shares": 250, "buy_price": 9.8, "sell_price": 10.1, "net_profit": 70.0, "trade_date": "2026-12-10"}],
        recent_txns=[
            {"side": "buy", "shares": 200, "price": 9.9, "txn_date": "2026-12-10", "note": "加仓"},
            {"side": "buy", "shares": 300, "price": 10.5, "txn_date": "2026-12-01", "note": "首次买入"},
        ],
    )
    assert r_quota["signal"] == "t_quota_used"
    assert r_quota["push_rule"] is None
    assert r_quota["t_context"]["available_t_shares"] == 50.0
    assert r_quota["t_context"]["today_buy_locked_shares"] == 200.0
    assert r_quota["t_context"]["today_closed_t_shares"] == 250.0

    # 5. Historical T summary & recent txn context included in reason and t_context
    r_hist = evaluate_intraday_t(
        market="cn",
        last_price=10.25,
        snap=snap_ok,
        has_position=True,
        shares=1000,
        now_dt=morning_dt,
        t_summary={"count": 4, "win_count": 1, "total_profit": -120.0, "total_cost_drop": -0.12},
        recent_txns=[{"side": "buy", "shares": 500, "price": 10.80, "txn_date": "2026-12-05", "note": "加仓"}],
    )
    assert r_hist["signal"] == "t_sell"
    assert r_hist["t_context"]["low_win_rate_warn"] is True
    assert "最近买入 10.8(12-05)" in r_hist["t_context"]["summary_line"]
    assert "胜率偏低" in r_hist["reason"]

    # 6. End-to-end refresh: when open reverse T hits target, "做T接回" fires with intraday ref and NO duplicate "日内做T"
    px_box = {"px": 12.25}

    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(
            symbol, market, "建设银行",
            price=px_box["px"], change_pct=-2.5 if px_box["px"] < 12.0 else 0.0,
            currency="CNY", date="2026-12-10",
            day_open=12.30, day_high=12.40, day_low=11.85, prev_close=12.30, vwap=12.25,
        )

    cfg = Config(data_dir=tmp_path / "data_t_ctx_e2e", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fake_fetcher, worker=False)
    with TestClient(app) as client:
        h = client.post(
            "/api/holdings",
            json={"symbol": "601939", "market": "cn", "name": "建设银行", "shares": 1000, "avg_cost": 12.50, "buy_date": "2026-12-01"},
        ).json()["holding"]
        hid = h["id"]
        client.post(
            f"/api/holdings/{hid}/t-trade/open",
            json={"direction": "reverse", "shares": 400, "entry_price": 12.40, "target_price": 12.00},
        )
        px_box["px"] = 11.90
        r_ref = client.post("/api/holdings/refresh")
        assert r_ref.status_code == 200
        h_after = r_ref.json()["holdings"][0]
        assert h_after["intraday_t"]["signal"] == "t_buyback"
        assert h_after["intraday_t"]["push_rule"] is None
        hist = client.get("/api/state").json()["history"]
        buyback_alerts = [e for e in hist if e["kind"] == "做T接回"]
        dup_intraday_alerts = [e for e in hist if e["kind"] == "日内做T"]
        assert buyback_alerts
        assert "日内参考：" in buyback_alerts[0]["body"]
        assert dup_intraday_alerts == []


def test_holding_strategy_fixes_trailing_stop_defensive_and_deep_trapped():
    from market_radar.indicators import snapshot as ind_snapshot

    # 1. Trailing stop must NOT fire when currently losing (e.g. peak +3.6%, now -1.64%)
    h_bank = {
        "symbol": "601939",
        "market": "cn",
        "name": "建设银行",
        "shares": 400,
        "avg_cost": 12.058,
        "last_price": 11.86,
        "cost_amount": 4823.2,
        "pnl_pct": -1.64,
        "peak_price": 12.49,
        "drawdown_from_peak_pct": 5.04,
        "take_profit_pct": 15.0,
        "stop_loss_pct": 8.0,
        "trailing_stop_pct": 5.0,
    }
    snap_bank = {"rsi14": 43.8, "ma250_dev": 18.3, "ann_vol_1y": 21.2, "max_dd_1y": -11.5, "drawdown_52w": -7.2}
    adv_bank = advise_holding_action(h_bank, percentile=97.9, snap=snap_bank)
    assert adv_bank["action"] == "hold"
    assert adv_bank["push_rule"] is None
    assert adv_bank["risk_profile"]["style"] == "defensive_dividend"

    diag_bank = diagnose_losing_holding(h_bank, percentile=97.9, snap=snap_bank)
    assert diag_bank is not None
    assert diag_bank["verdict"] != "avoid_add"

    # 2. Trailing stop DOES fire when profitable and peak gain reached arming threshold
    h_profit = {
        **h_bank,
        "last_price": 13.0,
        "pnl_pct": 7.81,
        "peak_price": 13.8,  # +14.4% peak gain >= 5% arm
        "drawdown_from_peak_pct": 5.8,
    }
    adv_profit = advise_holding_action(h_profit, percentile=90.0, snap=snap_bank)
    assert adv_profit["action"] == "sell"
    assert adv_profit["push_rule"] == "trailing_stop"

    # 3. Deeply trapped cyclical stock crashed >50% from 52w high must not be mislabeled "偏高位被套"
    h_copper = {
        "symbol": "000737",
        "market": "cn",
        "name": "北方铜业",
        "shares": 2000,
        "avg_cost": 16.467,
        "last_price": 9.86,
        "cost_amount": 32934.0,
        "pnl_pct": -40.12,
        "peak_price": 16.467,
        "drawdown_from_peak_pct": 40.12,
        "stop_loss_pct": 8.0,
    }
    snap_copper = {"rsi14": 47.7, "ma250_dev": -28.7, "ann_vol_1y": 55.8, "drawdown_52w": -53.84}
    adv_copper = advise_holding_action(h_copper, percentile=68.4, snap=snap_copper)
    assert adv_copper["action"] == "review"
    assert adv_copper["risk_profile"]["style"] == "high_vol"
    diag_copper = diagnose_losing_holding(h_copper, percentile=68.4, snap=snap_copper)
    assert diag_copper is not None
    assert diag_copper["verdict"] == "deep_caution"

    # 4. Live bar with 0 volume should not produce vol_ratio == 0.0
    start_d = date(2026, 10, 1)
    bars = [
        Bar((start_d + timedelta(days=i)).isoformat(), 10.0, 10.2, 9.8, 10.0 + i * 0.05, 100000.0)
        for i in range(35)
    ]
    bars.append(Bar((start_d + timedelta(days=35)).isoformat(), 10.5, 10.6, 10.4, 10.55, 0.0))
    s = ind_snapshot(bars, close_only=False)
    assert s["vol_ratio"] is not None and s["vol_ratio"] > 0.0
