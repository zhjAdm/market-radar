from datetime import datetime, timedelta, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.engine import (
    evaluate_rules,
    format_digest_body,
    is_market_open,
    snapshot_line,
)
from market_radar.notifier import BarkNotifier, normalize_bark_url
from market_radar.providers import (
    Quote,
    compute_percentile,
    fetch_cn_bars,
    fetch_cn_quote,
    fetch_yahoo_bars,
    fetch_yahoo_quote,
    to_eastmoney_secid,
    to_yahoo_symbol,
)


def test_symbol_normalization_and_percentile():
    assert to_eastmoney_secid("510300") == "1.510300"
    assert to_eastmoney_secid("159915") == "0.159915"
    assert to_eastmoney_secid("600519") == "1.600519"
    assert to_eastmoney_secid("000858") == "0.000858"
    assert to_yahoo_symbol("700", "hk") == "0700.HK"
    assert to_yahoo_symbol("QQQ", "us") == "QQQ"
    assert compute_percentile(10, list(range(1, 21))) == 50.0
    assert compute_percentile(10, [1, 2, 3]) is None


def test_bark_url_normalization():
    assert normalize_bark_url("https://api.day.app/myKey123/") == (
        "https://api.day.app/push",
        "myKey123",
    )
    assert normalize_bark_url("http://bark-server:8080/abc/defKey") == (
        "http://bark-server:8080/abc/push",
        "defKey",
    )
    with pytest.raises(ValueError):
        normalize_bark_url("")
    with pytest.raises(ValueError):
        normalize_bark_url("https://api.day.app/")


@pytest.mark.asyncio
async def test_cn_and_yahoo_providers_with_mock_http():
    def handler(req: httpx.Request):
        if "push2.eastmoney.com" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "f43": 4123,
                        "f58": "沪深300ETF",
                        "f59": 3,
                        "f60": 4050,
                        "f86": 1764658800,  # 2025-12-02 15:00 Beijing
                        "f162": 1250,
                        "f167": 135,
                        "f170": 180,
                    }
                },
            )
        if "push2his.eastmoney.com" in str(req.url):
            assert req.url.params["klt"] == "101"
            klines = [
                f"2025-01-{i:02d},{3.5 + i * 0.1:.3f},{3.55 + i * 0.1:.3f},{3.6 + i * 0.1:.3f},{3.4 + i * 0.1:.3f},{1000 + i}"
                for i in range(1, 21)
            ]
            return httpx.Response(200, json={"data": {"klines": klines}})
        if "query1.finance.yahoo.com" in str(req.url):
            day = 86400
            start = 1735660800  # 2025-01-01 00:00 UTC
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {
                                    "regularMarketPrice": 500.0,
                                    "regularMarketPreviousClose": 490.0,
                                    "regularMarketTime": start + 24 * day + 3600,
                                    "gmtoffset": -18000,
                                    "currency": "USD",
                                    "shortName": "Invesco QQQ",
                                },
                                "timestamp": [start + i * day + 14 * 3600 for i in range(25)],
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [300 + i * 10 for i in range(25)],
                                            "high": [305 + i * 10 for i in range(25)],
                                            "low": [295 + i * 10 for i in range(25)],
                                            "close": [300 + i * 10 for i in range(24)] + [None],
                                            "volume": [1e6] * 25,
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cn = await fetch_cn_quote(client, "510300")
        assert cn.price == 4.123
        assert cn.change_pct == 1.8
        assert cn.pe == 12.5
        assert cn.pb == 1.35
        assert cn.date == "2025-12-02"

        cn_bars = await fetch_cn_bars(client, "510300", 20)
        assert len(cn_bars) == 20
        first = cn_bars[0]
        assert (first.date, first.open, first.close, first.high, first.low) == ("2025-01-01", 3.6, 3.65, 3.7, 3.5)

        us = await fetch_yahoo_quote(client, "QQQ", "us")
        assert us.price == 500.0
        assert us.change_pct == 2.04
        assert us.currency == "USD"

        us_bars = await fetch_yahoo_bars(client, "QQQ", "us", 30)
        assert len(us_bars) == 24  # trailing None close dropped
        assert us_bars[0].date == "2025-01-01"  # 14:00 UTC - 5h = same day
        assert us_bars[-1].close == 530


def test_market_hours_and_rule_evaluation():
    tz = timezone(timedelta(hours=8))
    # Tuesday 10:30 Beijing -> CN & HK open, US closed
    tue_morning = datetime(2026, 12, 1, 10, 30, tzinfo=tz)
    assert is_market_open("cn", tue_morning)
    assert is_market_open("hk", tue_morning)
    assert not is_market_open("us", tue_morning)
    assert is_market_open("fx", tue_morning)

    # Sunday -> all closed
    sunday = datetime(2026, 12, 6, 14, 0, tzinfo=tz)
    assert not is_market_open("cn", sunday)
    assert not is_market_open("commodity", sunday)

    item = {
        "symbol": "510300",
        "name": "沪深300ETF",
        "price_above": None,
        "price_below": 3.8,
        "change_pct_above": None,
        "change_pct_below": -2.0,
        "grid_base": 4.0,
        "grid_step_pct": 5.0,
        "last_grid_level": 0,
        "val_low_pct": 20.0,
        "val_high_pct": 80.0,
    }
    quote = Quote("510300", "cn", "沪深300ETF", price=3.75, change_pct=-2.5, currency="CNY", percentile=15.0)
    alerts, new_level = evaluate_rules(item, quote)
    rules = {a[0] for a in alerts}
    assert {"price_below", "change_pct_below", "grid_-1", "val_low_pct"} == rules
    assert new_level == -1


def test_snapshot_line_and_percentile_hint_in_alerts():
    snap = {
        "trend": "震荡",
        "rsi14": 45.5,
        "macd_state": "死叉区·零轴上",
        "boll_pct_b": 19.9,
        "atr_pct": 1.32,
        "drawdown_52w": -3.06,
        "ma20": 1.250,
        "ma60": 1.223,
        "kdj_j": 1.5,
        "adx14": 15.0,
    }
    text = snapshot_line(snap)
    assert text == (
        "趋势 震荡 · ADX 15(震荡)\n"
        "MACD 死叉·零轴上(高位回调)\n"
        "RSI14 45.5(中性) · KDJ·J 1.5(偏冷)\n"
        "布林%B 19.9%(近下轨) · 日均波幅 1.32%\n"
        "MA20/60 1.250/1.223 · 距52周高 -3.06%"
    )

    item = {
        "symbol": "512890",
        "name": "红利低波ETF",
        "price_above": None,
        "price_below": None,
        "change_pct_above": None,
        "change_pct_below": None,
        "grid_base": None,
        "grid_step_pct": None,
        "last_grid_level": 0,
        "val_low_pct": 20.0,
        "val_high_pct": 85.0,
    }
    quote = Quote("512890", "cn", "红利低波ETF", price=1.232, change_pct=-0.48, currency="CNY", percentile=97.9)
    alerts, _ = evaluate_rules(item, quote, snap=snap)
    assert len(alerts) == 1
    rule_key, group, title, body = alerts[0]
    assert rule_key == "val_high_pct"
    assert group == "价格温度"
    assert "处于近5年高位" in title
    assert "高于近5年97.9%的时候" in body
    assert "【结论与建议】" in body
    assert "• 长期处于近5年高位（价格分位97.9%，非PE/PB）" in body
    assert "• 短线回调接近下轨（布林%B 19.9%近下轨、KDJ·J 1.5偏冷、MACD高位回调）" in body
    assert "【技术参考】" in body
    assert "布林%B 19.9%(近下轨)" in body
    assert "日均波幅 1.32%" in body
    assert "MA20/60 1.250/1.223" in body
    assert "KDJ·J 1.5(偏冷)" in body
    assert "ADX 15(震荡)" in body


def test_format_digest_body_mobile_layout():
    items = [
        {
            "symbol": "002186",
            "name": "全 聚 德",
            "last_price": 8.17,
            "last_change_pct": -4.11,
            "last_percentile": 6.0,
            "last_indicators": '{"trend": "空头", "rsi14": 40.0}',
        },
        {
            "symbol": "512890",
            "name": "红利低波ETF",
            "last_price": 1.245,
            "last_change_pct": 0.57,
            "last_percentile": 99.0,
            "last_indicators": '{"trend": "震荡", "rsi14": 51.4}',
        },
    ]
    body = format_digest_body(items)
    blocks = body.split("\n\n")
    assert len(blocks) == 2
    assert blocks[0].startswith("🔻 全聚德  8.17 (-4.11%)")
    assert "分位6% · 空头 · RSI40" in blocks[0]
    assert blocks[1].startswith("🔺 红利低波ETF  1.245 (+0.57%)")
    assert "分位99% · 震荡 · RSI51" in blocks[1]


@pytest.mark.asyncio
async def test_bark_notifier_posts_json():
    sent = []

    def handler(req: httpx.Request):
        sent.append((str(req.url), req.read().decode()))
        return httpx.Response(200, json={"code": 200, "message": "success"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = BarkNotifier(client)
        res = await notifier.send("https://api.day.app/testKey", title="Hi", body="Body", group="测试")
        assert res["code"] == 200
        assert sent[0][0] == "https://api.day.app/push"
        assert '"device_key":"testKey"' in sent[0][1] or '"device_key": "testKey"' in sent[0][1]


def test_app_auth_crud_refresh_and_bark_push(tmp_path):
    pushes = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(req.read().decode())
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    async def fake_fetcher(client, symbol, market):
        return Quote(symbol, market, "测试ETF", price=3.60, change_pct=-2.4, currency="CNY", percentile=12.0)

    config = Config(data_dir=tmp_path, admin_password="secret-pass")
    client_http = httpx.AsyncClient(transport=httpx.MockTransport(http_handler))
    app = create_app(config, http_client=client_http, fetcher=fake_fetcher, worker=False)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/state").status_code == 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/login", json={"password": "secret-pass"}).status_code == 200

        # Save Bark settings & test push
        s = client.post(
            "/api/settings",
            json={"bark_url": "https://api.day.app/demoKey", "digest_times": ["08:00", "15:10"]},
        )
        assert s.status_code == 200
        assert client.post("/api/test-bark", json={}).status_code == 200
        assert len(pushes) == 1

        # Add item, refresh -> triggers price_below + val_low_pct
        created = client.post(
            "/api/items",
            json={"symbol": "510300", "market": "cn", "price_below": 3.8, "val_low_pct": 20},
        )
        assert created.status_code == 200
        item_id = created.json()["id"]

        refreshed = client.post("/api/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["checked"] == 1
        assert refreshed.json()["triggered"] == 2
        assert len(pushes) == 2  # 1 test + 1 merged push for 2 simultaneous alerts
        assert "合并提醒" in pushes[1]

        # Second immediate refresh is suppressed by cooldown
        refreshed2 = client.post("/api/refresh")
        assert refreshed2.json()["triggered"] == 0
        assert len(pushes) == 2

        # Send manual digest
        assert client.post("/api/digest").status_code == 200
        assert len(pushes) == 3

        # Delete item
        assert client.delete(f"/api/items/{item_id}").status_code == 200
        assert client.get("/api/state").json()["items"] == []
