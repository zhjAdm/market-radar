from datetime import date, timedelta
import json
import math

import httpx
import pytest
from starlette.testclient import TestClient

from market_radar import indicators as ind
from market_radar.app import create_app
from market_radar.backtest import run_backtest
from market_radar.config import Config
from market_radar.history import FULL_DAYS, INCREMENTAL_DAYS, HistoryService, merge_live_bar
from market_radar.providers import Bar, Quote
from market_radar.store import Store
from market_radar.strategies import TEMPLATES, compute_events, live_signals, normalize_params


def _make_bars(closes: list[float], start: date = date(2024, 1, 1), spread: float = 0.01) -> list[Bar]:
    bars = []
    for i, c in enumerate(closes):
        d = (start + timedelta(days=i)).isoformat()
        bars.append(Bar(d, c, c * (1 + spread), c * (1 - spread), c, 1000.0 + i))
    return bars


# --- 1. Indicators ---


def test_sma_ema_rma_exact():
    vals = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    s = ind.sma(vals, 3)
    assert s[:2] == [None, None]
    assert s[2:] == [2.0, 3.0, 4.0, 5.0]

    e = ind.ema(vals, 3)
    assert e[:2] == [None, None]
    assert e[2] == pytest.approx(2.0)  # SMA seed
    assert e[3] == pytest.approx(0.5 * 4.0 + 0.5 * 2.0)  # alpha = 2/(3+1) = 0.5
    assert e[4] == pytest.approx(0.5 * 5.0 + 0.5 * 3.0)

    r = ind.rma(vals, 3)
    assert r[2] == pytest.approx(2.0)
    assert r[3] == pytest.approx((2.0 * 2 + 4.0) / 3)


def test_rsi_bollinger_atr_donchian_and_crosses():
    up = [float(i) for i in range(1, 30)]
    r_up = ind.rsi(up, 14)
    assert r_up[13] is None
    assert r_up[14] == pytest.approx(100.0)
    assert r_up[-1] == pytest.approx(100.0)

    flat = [10.0] * 25
    assert ind.rsi(flat, 14)[-1] == pytest.approx(50.0)

    mid, upper, lower = ind.bollinger([10.0, 12.0, 10.0, 12.0, 10.0], period=4, k=2.0)
    assert mid[3] == pytest.approx(11.0)
    assert upper[3] == pytest.approx(13.0)  # pop stdev of [10,12,10,12] == 1.0
    assert lower[3] == pytest.approx(9.0)

    bars = _make_bars([100.0 + i for i in range(25)], spread=0.02)
    highs = [b.high for b in bars]
    lows = [b.low for b in bars]
    closes = [b.close for b in bars]

    a = ind.atr(highs, lows, closes, 14)
    assert a[12] is None and a[13] is not None and a[-1] > 0

    du, dl = ind.donchian(highs, lows, 5)
    assert du[4] is None
    assert du[5] == max(highs[:5])
    assert dl[5] == min(lows[:5])

    assert ind.cross_above([1, 2, 3], [2, 2, 2]) == [False, False, True]
    assert ind.cross_below([3, 2, 1], [2, 2, 2]) == [False, False, True]


def test_drawdown_percentile_and_snapshot():
    closes = [100.0] * 30 + [120.0] + [102.0] * 10
    bars = _make_bars(closes, spread=0.0)
    dd = ind.drawdown_from_high([b.close for b in bars], [b.high for b in bars], lookback=250)
    assert dd[30] == pytest.approx(0.0)
    assert dd[-1] == pytest.approx((102.0 / 120.0 - 1) * 100.0)

    snap = ind.snapshot(bars)
    assert snap["bars"] == len(bars)
    assert snap["rsi14"] is not None
    assert snap["drawdown_52w"] == pytest.approx(-15.0)


# --- 2. History cache & live bar merge ---


@pytest.mark.asyncio
async def test_history_service_caches_and_refreshes_incrementally(tmp_path):
    store = Store(tmp_path / "h.db")
    calls = []

    async def fake_bars_fetcher(client, symbol, market, days):
        calls.append(days)
        return _make_bars([10.0 + i * 0.1 for i in range(80)])

    svc = HistoryService(store, client=None, bars_fetcher=fake_bars_fetcher, refresh_seconds=3600)
    bars1 = await svc.get_bars("510300", "cn")
    assert len(bars1) == 80
    assert calls == [FULL_DAYS]

    # Within TTL -> served from SQLite without calling provider
    bars2 = await svc.get_bars("510300", "cn")
    assert len(bars2) == 80
    assert calls == [FULL_DAYS]

    # Forced refresh -> incremental window
    bars3 = await svc.get_bars("510300", "cn", force=True)
    assert len(bars3) == 80
    assert calls == [FULL_DAYS, INCREMENTAL_DAYS]
    store.close()


def test_merge_live_bar():
    bars = _make_bars([10.0, 10.5], start=date(2025, 1, 1), spread=0.01)
    # Same date -> updates high/close
    same = merge_live_bar(bars, Quote("X", "cn", "X", price=11.0, change_pct=4.7, date="2025-01-02"))
    assert len(same) == 2
    assert same[-1].close == 11.0
    assert same[-1].high == 11.0

    # Next date -> appends new bar
    nxt = merge_live_bar(bars, Quote("X", "cn", "X", price=11.2, change_pct=6.6, date="2025-01-03"))
    assert len(nxt) == 3
    assert nxt[-1].date == "2025-01-03"
    assert nxt[-1].close == 11.2

    # Older date -> ignored
    old = merge_live_bar(bars, Quote("X", "cn", "X", price=9.0, change_pct=-10.0, date="2025-01-01"))
    assert len(old) == 2
    assert old[-1].close == 10.5


# --- 3. Strategy templates & validation ---


def test_normalize_params_validation():
    p = normalize_params("ma_cross", {"fast": "10", "slow": "30", "ma_type": "ema"})
    assert p == {"fast": 10, "slow": 30, "ma_type": "ema", "adx_min": 0}

    with pytest.raises(ValueError):
        normalize_params("ma_cross", {"fast": 30, "slow": 20})
    with pytest.raises(ValueError):
        normalize_params("rsi_reversal", {"low": 70, "high": 30})
    with pytest.raises(ValueError):
        normalize_params("nonexistent", {})


def test_ma_cross_edge_trigger_and_smart_grid_confirmation():
    # Flat then steep drop then steep rally -> produces death cross then golden cross
    closes = [100.0] * 15 + [100.0 - i * 2.0 for i in range(1, 15)] + [72.0 + i * 3.0 for i in range(1, 20)]
    bars = _make_bars(closes)
    p = normalize_params("ma_cross", {"fast": 3, "slow": 10})
    ev = compute_events("ma_cross", bars, p)
    assert sum(ev["death"]) == 1
    assert sum(ev["golden"]) == 1

    # Smart grid with turning-point confirmation:
    # Base=100, step=5%, confirm=2%: drops to 94 (enters level -1), drops further to 90, rebounds to 92 (> 90*1.02)
    grid_closes = [100.0, 96.0, 94.0, 90.0, 90.5, 92.5]
    grid_bars = _make_bars(grid_closes, spread=0.0)
    gp = normalize_params("smart_grid", {"base": 100, "step_pct": 5, "mode": "arith", "confirm_pct": 2})
    gev = compute_events("smart_grid", grid_bars, gp, start_index=0)
    assert gev["grid_buy"] == [False, False, False, False, False, True]


# --- 4. Backtester ---


def test_backtest_signal_study_and_pair_trades():
    # Sinusoidal price wave -> clean MA crosses
    closes = [100.0 + 15.0 * math.sin(i / 8.0) for i in range(160)]
    bars = _make_bars(closes)
    p = normalize_params("ma_cross", {"fast": 5, "slow": 15})
    res = run_backtest("ma_cross", bars, p, fee_pct=0.05)

    assert res["bars"] == 160
    assert res["pair"] is not None
    assert res["pair"]["trades"] >= 2
    assert set(res["baseline"].keys()) == {"5", "20", "60"}
    assert len(res["signals"]) == 2

    with pytest.raises(ValueError):
        run_backtest("ma_cross", bars[:30], p)


# --- 5. End-to-end API & edge-triggered Bark delivery ---


def test_api_strategy_rules_edge_trigger_and_backtest(tmp_path):
    pushes = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(json.loads(req.read().decode()))
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    # Construct 79 daily bars where close sits at 100, then live quote jumps to 115 -> breaks 20-day high!
    hist_bars = _make_bars([100.0] * 79, start=date(2025, 1, 1), spread=0.005)
    live_date = (date(2025, 1, 1) + timedelta(days=79)).isoformat()

    async def fake_quote(client, symbol, market):
        return Quote(symbol, market, "测试ETF", price=115.0, change_pct=15.0, currency="CNY", date=live_date)

    async def fake_bars(client, symbol, market, days):
        return hist_bars

    config = Config(data_dir=tmp_path, admin_password="")
    client_http = httpx.AsyncClient(transport=httpx.MockTransport(http_handler))
    app = create_app(config, http_client=client_http, fetcher=fake_quote, bars_fetcher=fake_bars, worker=False)

    with TestClient(app) as client:
        client.post("/api/settings", json={"bark_url": "https://api.day.app/demoKey"})
        item = client.post("/api/items", json={"symbol": "510300", "market": "cn"}).json()
        item_id = item["id"]

        # State exposes all 9 strategy templates
        st = client.get("/api/state").json()
        assert len(st["templates"]) == len(TEMPLATES)

        # Create Donchian breakout rule
        rule = client.post(
            f"/api/items/{item_id}/rules",
            json={"template": "donchian_breakout", "params": {"period": 20, "atr_period": 14, "atr_mult": 2.0}},
        )
        assert rule.status_code == 200
        rule_id = rule.json()["id"]

        # First refresh -> triggers breakout_up once and populates indicators
        r1 = client.post("/api/refresh").json()
        assert r1["triggered"] == 1
        assert len(pushes) == 1
        assert "唐奇安通道突破" in pushes[0]["title"]
        snap = json.loads(r1["items"][0]["last_indicators"])
        assert snap["bars"] == 80
        assert snap["rsi14"] is not None

        # Second refresh on the same bar -> deduped, no duplicate push
        r2 = client.post("/api/refresh").json()
        assert r2["triggered"] == 0
        assert len(pushes) == 1

        # Backtest endpoint works using cached bars
        bt = client.post(
            "/api/backtest",
            json={"item_id": item_id, "template": "donchian_breakout", "params": {"period": 20}},
        )
        assert bt.status_code == 200
        assert bt.json()["bars"] == 79

        # Update rule & delete item cascades rule cleanup
        upd = client.put(f"/api/rules/{rule_id}", json={"enabled": False})
        assert upd.status_code == 200 and upd.json()["enabled"] == 0
        assert client.delete(f"/api/items/{item_id}").status_code == 200
        assert client.get("/api/state").json()["rules"] == []
