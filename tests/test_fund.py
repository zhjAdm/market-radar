from datetime import date, datetime, timedelta, timezone
import json

import httpx
import pytest
from starlette.testclient import TestClient

from market_radar import indicators
from market_radar.app import create_app
from market_radar.backtest import run_backtest
from market_radar.config import Config
from market_radar.engine import RadarEngine, is_fund_nav_sync_window, is_market_open, snapshot_line
from market_radar.store import Store
from market_radar.providers import (
    Bar,
    EASTMONEY_BREAKER,
    Quote,
    configure_cn_provider,
    fetch_fund_bars,
    fetch_fund_quote,
    to_fund_code,
)
from market_radar.recommend import (
    evaluate_fund_metrics,
    format_fund_rotation_push,
    rank_fund_rotation,
)
from market_radar.strategies import compute_events, normalize_params

TZ_BJ = timezone(timedelta(hours=8))


def _make_bars(closes: list[float], start: date = date(2024, 1, 2)) -> list[Bar]:
    return [
        Bar((start + timedelta(days=i)).isoformat(), c, c, c, c, 0.0)
        for i, c in enumerate(closes)
    ]


def test_fund_code_and_market_hours():
    assert to_fund_code("110011") == "110011"
    assert to_fund_code("OF005827") == "005827"
    with pytest.raises(ValueError):
        to_fund_code("QQQ")

    # Weekday 14:40 Beijing (intraday before 15:00 cutoff) -> open
    assert is_market_open("fund", datetime(2026, 12, 1, 14, 40, tzinfo=TZ_BJ))
    # Weekday 15:05 Beijing (past 15:00 order cutoff) -> closed for trade alerts
    assert not is_market_open("fund", datetime(2026, 12, 1, 15, 5, tzinfo=TZ_BJ))
    # Weekday 08:58 Beijing (pre-open) -> closed
    assert not is_market_open("fund", datetime(2026, 12, 1, 8, 58, tzinfo=TZ_BJ))
    # Weekday 21:00 Beijing (evening official NAV publish) -> closed for trade alerts, open for silent NAV sync
    assert not is_market_open("fund", datetime(2026, 12, 1, 21, 0, tzinfo=TZ_BJ))
    assert is_fund_nav_sync_window(datetime(2026, 12, 1, 21, 0, tzinfo=TZ_BJ))
    # Weekday 17:00 Beijing -> closed for both
    assert not is_market_open("fund", datetime(2026, 12, 1, 17, 0, tzinfo=TZ_BJ))
    assert not is_fund_nav_sync_window(datetime(2026, 12, 1, 17, 0, tzinfo=TZ_BJ))
    # China National Day -> closed for both (shares CN holiday calendar)
    assert not is_market_open("fund", datetime(2026, 10, 1, 14, 40, tzinfo=TZ_BJ))
    assert not is_fund_nav_sync_window(datetime(2026, 10, 1, 21, 0, tzinfo=TZ_BJ))


@pytest.mark.asyncio
async def test_fund_evening_window_silently_syncs_nav_without_pushing_alerts(tmp_path):
    async def _fake_fetcher(_client, symbol: str, market: str) -> Quote:
        return Quote(
            symbol=symbol,
            market=market,
            name="广发纳斯达克100ETF联接人民币(QDII)C",
            price=2.40,
            change_pct=3.5,
            currency="CNY",
            date="2026-12-10",
        )

    async def _fake_bars(_client, _symbol: str, _market: str, _days: int = 1250):
        return _make_bars([2.0 + i * 0.01 for i in range(30)])

    cfg = Config(data_dir=tmp_path / "fund_evening_sync", admin_password="", session_secret="test-secret")
    store = Store(cfg.data_dir / "radar.db")
    async with httpx.AsyncClient() as http_client:
        engine = RadarEngine(store, cfg, http_client, fetcher=_fake_fetcher, bars_fetcher=_fake_bars)

        # Create a fund holding that would trigger take_profit (+20% >= +10%) if alerts were enabled
        h = store.create_holding(
            {
                "symbol": "006479",
                "market": "fund",
                "name": "广发纳斯达克100ETF联接人民币(QDII)C",
                "shares": 1000,
                "avg_cost": 2.00,
                "buy_date": "2026-10-01",
                "take_profit_pct": 10.0,
            },
            user_id=1,
        )

        # 1. Evening 21:00 CST -> silently updates NAV to 2.40, triggers 0 alerts
        res_eve = await engine.run_cycle(force=False, now_dt=datetime(2026, 12, 10, 21, 0, tzinfo=TZ_BJ))
        assert res_eve["checked"] == 1
        assert res_eve["triggered"] == 0
        updated_eve = store.get_holding(h["id"], user_id=1)
        assert updated_eve["last_price"] == 2.40
        assert store.list_history(user_id=1) == []

        # 2. Morning 08:58 CST -> skipped completely (neither sync nor alert)
        res_pre = await engine.run_cycle(force=False, now_dt=datetime(2026, 12, 11, 8, 58, tzinfo=TZ_BJ))
        assert res_pre["checked"] == 0
        assert res_pre["triggered"] == 0

        # 3. Intraday 14:30 CST -> evaluates and triggers take_profit alert before 15:00 cutoff
        res_day = await engine.run_cycle(force=False, now_dt=datetime(2026, 12, 11, 14, 30, tzinfo=TZ_BJ))
        assert res_day["checked"] == 1
        assert res_day["triggered"] >= 1
        assert any(e["kind"] == "持仓止盈" for e in store.list_history(user_id=1))
    store.close()


@pytest.mark.asyncio
async def test_fund_provider_intraday_estimate_fallback_and_bars():
    def handler(req: httpx.Request):
        url = str(req.url)
        if "fundgz.1234567.com.cn/js/110011.js" in url:
            body = 'jsonpgz({"fundcode":"110011","name":"易方达优质精选混合(QDII)","jzrq":"2026-12-01","dwjz":"5.1200","gsz":"5.1840","gszzl":"1.25","gztime":"2026-12-02 14:50"});'
            return httpx.Response(200, text=body)
        if "fundgz.1234567.com.cn/js/004672.js" in url:
            return httpx.Response(404)
        if "api.fund.eastmoney.com/f10/lsjz" in url:
            return httpx.Response(
                200,
                json={
                    "Data": {
                        "LSJZList": [
                            {"FSRQ": "2026-12-01", "DWJZ": "1.1234", "JZZZL": "0.05"},
                            {"FSRQ": "2026-11-30", "DWJZ": "1.1228", "JZZZL": "0.02"},
                        ]
                    }
                },
            )
        if "pingzhongdata/110011.js" in url:
            base_ms = 1735689600000  # 2025-01-01 UTC
            trend = [{"x": base_ms + i * 86400000, "y": round(4.0 + i * 0.05, 4)} for i in range(30)]
            js = f'var fS_name = "易方达优质精选"; var Data_netWorthTrend = {json.dumps(trend)};'
            return httpx.Response(200, text=js)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        q = await fetch_fund_quote(client, "110011")
        assert q.symbol == "110011"
        assert q.market == "fund"
        assert q.price == 5.184
        assert q.change_pct == 1.25
        assert q.date == "2026-12-02"

        # Bond fund with 404 intraday estimate falls back to lsjz
        q_bond = await fetch_fund_quote(client, "004672")
        assert q_bond.price == 1.1234
        assert q_bond.change_pct == 0.05
        assert q_bond.date == "2026-12-01"

        bars = await fetch_fund_bars(client, "110011", days=20)
        assert len(bars) == 20
        assert bars[0].open == bars[0].close == bars[0].high == bars[0].low


@pytest.mark.asyncio
async def test_fund_quote_falls_back_to_tencent_on_eastmoney_timeout():
    def handler(req: httpx.Request):
        url = str(req.url)
        if "1234567.com.cn" in url or "eastmoney.com" in url:
            raise httpx.ConnectTimeout("timeout")
        if "qt.gtimg.cn/q=jj020603" in url:
            raw = 'v_jj020603="020603~易方达中证红利低波动ETF联接发起式C~0.0000~0.0000~~1.1115~1.2105~0.4882~2026-12-04~";'
            return httpx.Response(200, content=raw.encode("gbk"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        configure_cn_provider(source="auto")
        q = await fetch_fund_quote(client, "020603")
        assert q.symbol == "020603"
        assert q.market == "fund"
        assert q.name == "易方达中证红利低波动ETF联接发起式C"
        assert q.price == 1.1115
        assert q.change_pct == 0.49
        assert q.date == "2026-12-04"


@pytest.mark.asyncio
async def test_eastmoney_circuit_breaker_and_tencent_source_switch(monkeypatch):
    em_calls = 0

    def handler(req: httpx.Request):
        nonlocal em_calls
        url = str(req.url)
        if "1234567.com.cn" in url or "eastmoney.com" in url:
            em_calls += 1
            raise httpx.ConnectTimeout("timeout")
        if "qt.gtimg.cn/q=jj020603" in url:
            raw = 'v_jj020603="020603~测试红利C~0.0000~0.0000~~1.1115~1.2105~0.4882~2026-12-04~";'
            return httpx.Response(200, content=raw.encode("gbk"))
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # 1. Auto mode: 1st call hits fundgz + lsjz (2 timeouts) -> trips breaker -> falls back to Tencent
        configure_cn_provider(source="auto")
        q1 = await fetch_fund_quote(client, "020603")
        assert q1.price == 1.1115
        assert em_calls == 2
        assert EASTMONEY_BREAKER.is_open() is True

        # 2. 2nd call skips EastMoney completely (0 new EastMoney calls!) and returns instantly via Tencent
        q2 = await fetch_fund_quote(client, "020603")
        assert q2.price == 1.1115
        assert em_calls == 2

        # 3. Explicit CN_DATA_SOURCE=tencent skips EastMoney from the very first call
        em_calls = 0
        configure_cn_provider(source="tencent")
        q3 = await fetch_fund_quote(client, "020603")
        assert q3.price == 1.1115
        assert em_calls == 0

        # Reset back to default auto
        configure_cn_provider(source="auto")

    # 4. Config.from_env parses CN_DATA_SOURCE and CN_HTTP_PROXY
    monkeypatch.setenv("CN_DATA_SOURCE", "tencent")
    monkeypatch.setenv("CN_HTTP_PROXY", "http://100.64.0.1:8888")
    cfg = Config.from_env()
    assert cfg.cn_data_source == "tencent"
    assert cfg.cn_http_proxy == "http://100.64.0.1:8888"


def test_smart_dca_and_fund_trailing_strategies_and_backtest():
    # Build synthetic NAV series: flat at 1.0 for 70 bars, drop to 0.80 (triggers 1.5x & 2.0x),
    # then rally to 1.25 (triggers trim & trailing stop after pullback to 1.15).
    closes = (
        [1.0] * 70
        + [0.94, 0.90, 0.85, 0.80, 0.82]  # dip -20% from 1.0
        + [0.88, 0.95, 1.02, 1.08, 1.14, 1.20, 1.25, 1.24, 1.17, 1.15]
    )
    bars = _make_bars(closes)

    dca_params = normalize_params("smart_dca", {"ma_period": 60, "low_pct": 5, "deep_pct": 15, "high_pct": 15})
    dca_events = compute_events("smart_dca", bars, dca_params, 0)
    assert any(dca_events["dca_boost"])
    assert any(dca_events["dca_double"])
    assert any(dca_events["dca_trim"])

    with pytest.raises(ValueError):
        normalize_params("smart_dca", {"low_pct": 20, "deep_pct": 10})

    # Fund trailing stop enforces min_hold_bars=7 before allowing sell
    trail_params = normalize_params(
        "fund_trailing",
        {"lookback": 60, "dip_pct": 12, "target_pct": 15, "trail_pct": 5, "min_hold_bars": 7, "stop_loss_pct": 0},
    )
    trail_events = compute_events("fund_trailing", bars, trail_params, 0)
    buy_idxs = [i for i, v in enumerate(trail_events["fund_buy"]) if v]
    sell_idxs = [i for i, v in enumerate(trail_events["fund_sell"]) if v]
    assert len(buy_idxs) == 1
    assert len(sell_idxs) == 1
    assert sell_idxs[0] - buy_idxs[0] >= 7

    bt = run_backtest("fund_trailing", bars, trail_params, fee_pct=0.15)
    assert bt["pair"] is not None
    assert bt["pair"]["closed_trades"] == 1
    assert bt["pair"]["total_return"] > 0


def test_fund_rotation_ranking_risk_on_and_defensive_mode():
    # Risk-on: fund A up strongly, fund B down, bond C flat
    up_closes = [1.0 + i * 0.01 for i in range(130)]
    down_closes = [2.0 - i * 0.01 for i in range(130)]
    bond_closes = [1.0 + i * 0.0002 for i in range(130)]

    m_up = evaluate_fund_metrics(up_closes)
    m_down = evaluate_fund_metrics(down_closes)
    m_bond = evaluate_fund_metrics(bond_closes)
    assert m_up["ret_20d"] > 0 and m_up["above_ma20"] is True
    assert m_down["ret_20d"] < 0 and m_down["dca_mult"] >= 1.5

    rot_on = rank_fund_rotation([
        {"symbol": "110020", "name": "沪深300联接", "defensive": False, **m_up},
        {"symbol": "012804", "name": "恒生科技联接", "defensive": False, **m_down},
        {"symbol": "004672", "name": "博时短债", "defensive": True, **m_bond},
    ])
    assert rot_on["defensive_mode"] is False
    by_sym = {x["symbol"]: x for x in rot_on["items"]}
    assert by_sym["110020"]["signal"] == "hold"
    assert by_sym["012804"]["signal"] == "watch"
    assert by_sym["004672"]["signal"] == "standby"

    # Defensive mode: all risk funds down -> switch to defensive bond
    rot_def = rank_fund_rotation([
        {"symbol": "110020", "name": "沪深300联接", "defensive": False, **m_down},
        {"symbol": "004672", "name": "博时短债", "defensive": True, **m_bond},
    ])
    assert rot_def["defensive_mode"] is True
    by_sym_def = {x["symbol"]: x for x in rot_def["items"]}
    assert by_sym_def["004672"]["signal"] == "defensive"
    title, body = format_fund_rotation_push(rot_def)
    assert "短债防守" in title and "博时短债" in body


def test_fund_rotation_api_and_push(tmp_path):
    pushes = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(req.read().decode())
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    async def fake_fetcher(client, symbol, market):
        slope = 0.015 if symbol == "161130" else 0.002
        last_p = round(1.0 + 130 * slope, 4)
        return Quote(symbol, market, f"基金{symbol}", price=last_p, change_pct=0.8, currency="CNY")

    async def fake_bars_fetcher(client, symbol, market, days):
        # Give 161130 strongest uptrend
        slope = 0.015 if symbol == "161130" else 0.002
        return _make_bars([1.0 + i * slope for i in range(130)])

    config = Config(data_dir=tmp_path)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(http_handler))
    app = create_app(
        config,
        http_client=http_client,
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars_fetcher,
        worker=False,
    )

    with TestClient(app) as client:
        assert client.post("/api/settings", json={"bark_url": "https://api.day.app/demoKey"}).status_code == 200
        # Create a fund watchlist item
        created = client.post("/api/items", json={"symbol": "110011", "market": "fund"})
        assert created.status_code == 200

        scan = client.post("/api/fund-rotation/scan")
        assert scan.status_code == 200
        data = scan.json()
        assert data["defensive_mode"] is False
        assert len(data["items"]) == 8
        assert data["items"][0]["symbol"] == "161130"
        assert data["items"][0]["signal"] == "hold"

        pushed = client.post("/api/fund-rotation/push")
        assert pushed.status_code == 200
        assert len(pushes) == 1


@pytest.mark.asyncio
async def test_fund_forward_adjusted_ac_worth_and_native_snapshot():
    # Simulate a fund that split 2:1 (unit NAV halved from 2.0 -> 1.0) while cumulative ACWorth kept rising smoothly.
    def handler(req: httpx.Request):
        if "pingzhongdata/009708.js" in str(req.url):
            base_ms = 1735689600000
            unit_trend = [{"x": base_ms + i * 86400000, "y": 2.0 if i < 10 else 1.0 + (i - 10) * 0.01} for i in range(20)]
            ac_trend = [[base_ms + i * 86400000, round(2.0 + i * 0.02, 4)] for i in range(20)]
            js = (
                'var fS_name = "中欧测试基金A"; '
                f"var Data_netWorthTrend = {json.dumps(unit_trend)}; "
                f"var Data_ACWorthTrend = {json.dumps(ac_trend)};"
            )
            return httpx.Response(200, text=js)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        bars = await fetch_fund_bars(client, "009708", days=30)
        assert len(bars) == 20
        # Forward-adjusted series must be monotonically increasing (no artificial -50% split drop)
        assert all(bars[i].close > bars[i - 1].close for i in range(1, len(bars)))
        # And latest bar aligns exactly with latest unit NAV (1.09)
        assert bars[-1].close == pytest.approx(1.09, abs=1e-4)

    # Pure fund snapshot metrics & Bark snapshot_line formatting
    closes = [1.0 + i * 0.004 for i in range(150)] + [1.6 - i * 0.005 for i in range(40)] + [1.4 + i * 0.003 for i in range(70)]
    snap = indicators.snapshot(_make_bars(closes), close_only=True)
    assert snap["close_only"] is True
    assert snap["kdj_j"] is None and snap["adx14"] is None and snap["atr_pct"] is None
    assert snap["ret_20d"] is not None and snap["ret_60d"] is not None and snap["ret_250d"] is not None
    assert snap["max_dd_1y"] is not None and snap["max_dd_1y"] < 0
    assert snap["ann_vol_1y"] is not None and snap["ann_vol_1y"] > 0
    assert snap["sharpe_1y"] is not None
    assert snap["ma250_dev"] is not None and snap["dca_label"] is not None

    txt = snapshot_line(snap)
    assert "1年最大回撤" in txt
    assert "年化波动" in txt
    assert "夏普" in txt
    assert "KDJ" not in txt

