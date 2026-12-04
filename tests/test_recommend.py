from datetime import date, timedelta
import json

import httpx
from starlette.testclient import TestClient

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.providers import Bar, Quote
from market_radar.recommend import (
    DISCOVERY_UNIVERSE,
    format_recommendations_push,
    score_item,
)


def _make_bars(closes: list[float], start: date = date(2024, 1, 1), spread: float = 0.01) -> list[Bar]:
    bars = []
    for i, c in enumerate(closes):
        d = (start + timedelta(days=i)).isoformat()
        bars.append(Bar(d, c, c * (1 + spread), c * (1 - spread), c, 1000.0 + i))
    return bars


def test_score_item_tiers_and_pending():
    pending = score_item(None, None, None)
    assert pending["score"] is None
    assert pending["level"] == "待刷新"

    strong_buy = score_item(
        percentile=8.5,
        snap={
            "rsi14": 22.0,
            "boll_pct_b": -3.0,
            "kdj_j": -5.0,
            "macd_state": "金叉区·零轴下",
            "trend": "震荡",
            "drawdown_52w": -24.0,
        },
        change_pct=-2.8,
    )
    assert strong_buy["score"] >= 80
    assert strong_buy["level"] == "重点关注"
    assert strong_buy["tone"] == "good"
    assert "长期低位叠加短线超卖" in strong_buy["summary"]
    assert any("极低位" in r for r in strong_buy["reasons"])

    neutral = score_item(
        percentile=50.0,
        snap={"rsi14": 50.0, "boll_pct_b": 50.0, "kdj_j": 50.0, "trend": "震荡"},
        change_pct=0.2,
    )
    assert 40 <= neutral["score"] <= 60
    assert neutral["level"] == "中性观望"
    assert neutral["tone"] == "neutral"

    high_warn = score_item(
        percentile=95.0,
        snap={
            "rsi14": 78.0,
            "boll_pct_b": 105.0,
            "kdj_j": 108.0,
            "macd_state": "死叉区·零轴上",
            "trend": "震荡",
            "drawdown_52w": -0.5,
        },
        change_pct=3.5,
    )
    assert high_warn["score"] <= 25
    assert high_warn["level"] == "高位警惕"
    assert high_warn["tone"] == "bad"
    assert "追高风险" in high_warn["summary"]

    high_pullback = score_item(
        percentile=92.0,
        snap={"rsi14": 28.0, "boll_pct_b": 5.0, "kdj_j": -2.0},
        change_pct=-1.2,
    )
    assert "长期高位但短线明显回调" in high_pullback["summary"]


def test_format_recommendations_push():
    items = [
        {
            "symbol": "512010",
            "name": "医药ETF",
            "price": 0.412,
            "change_pct": -1.5,
            "percentile": 12.0,
            "recommendation": {
                "score": 82,
                "level": "重点关注",
                "reasons": ["近5年低位(12.0%)", "RSI偏冷(31.2)"],
            },
        },
        {
            "symbol": "513100",
            "name": "纳指ETF",
            "price": 1.65,
            "change_pct": 1.2,
            "percentile": 92.0,
            "recommendation": {
                "score": 28,
                "level": "偏高谨慎",
                "reasons": ["近5年极高位(92.0%)"],
            },
        },
    ]
    title, body = format_recommendations_push(items, top_n=1)
    assert "Top 1" in title
    assert "医药ETF(512010)" in body
    assert "82分 [重点关注]" in body
    assert "纳指ETF" not in body


def test_recommendations_api_watchlist_scan_and_push(tmp_path):
    sent_bark: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_bark.append(json.loads(request.content.decode()))
        return httpx.Response(200, json={"code": 200, "message": "success"})

    async def fake_fetcher(client, symbol, market):
        if symbol == "512010":
            return Quote(symbol, market, "医药ETF", price=50.0, change_pct=-2.8, currency="CNY")
        if symbol == "513100":
            return Quote(symbol, market, "纳指ETF", price=150.0, change_pct=2.2, currency="CNY")
        return Quote(symbol, market, symbol, price=100.0, change_pct=0.1, currency="CNY")

    async def fake_bars_fetcher(client, symbol, market, days):
        if symbol == "512010":
            # Steady decline so latest price is low percentile & oversold
            closes = [120.0 - i * 0.6 for i in range(110)]
            return _make_bars(closes)
        if symbol == "513100":
            # Steady rally so latest price is high percentile & overbought
            closes = [60.0 + i * 0.8 for i in range(110)]
            return _make_bars(closes)
        closes = [100.0 + ((i % 4) - 1.5) * 0.5 for i in range(110)]
        return _make_bars(closes)

    cfg = Config(data_dir=tmp_path, default_bark_url="https://api.day.app/testkey")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(
        cfg,
        http_client=client,
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars_fetcher,
        worker=False,
    )

    with TestClient(app) as tc:
        # 1. Add a watchlist item and refresh -> state includes recommendation score
        r = tc.post("/api/items", json={"symbol": "512010", "market": "cn", "name": "医药ETF"})
        assert r.status_code == 200
        ref = tc.post("/api/refresh")
        assert ref.status_code == 200
        items = ref.json()["items"]
        assert len(items) == 1
        rec = items[0]["recommendation"]
        assert rec["score"] is not None
        assert rec["score"] >= 62
        assert rec["level"] in ("重点关注", "偏低关注")

        # 2. Before scan, GET /api/recommendations returns metadata & empty items
        pre = tc.get("/api/recommendations")
        assert pre.status_code == 200
        pre_data = pre.json()
        assert pre_data["items"] == []
        assert pre_data["universe_size"] == len(DISCOVERY_UNIVERSE)
        assert "broad" in pre_data["categories"]

        # 3. POST /api/recommendations/scan evaluates universe, sorts descending, marks in_watchlist
        scan = tc.post("/api/recommendations/scan")
        assert scan.status_code == 200
        scan_data = scan.json()
        assert len(scan_data["items"]) == len(DISCOVERY_UNIVERSE)
        assert scan_data["scanned_at"] > 0
        scores = [x["recommendation"]["score"] for x in scan_data["items"]]
        assert scores == sorted(scores, reverse=True)
        # 512010 should rank #1 and be marked in_watchlist=True
        top = scan_data["items"][0]
        assert top["symbol"] == "512010"
        assert top["in_watchlist"] is True
        # 513100 should rank at the bottom
        assert scan_data["items"][-1]["symbol"] == "513100"
        assert scan_data["items"][-1]["in_watchlist"] is False

        # 4. POST /api/recommendations/push sends Bark push and records history
        push = tc.post("/api/recommendations/push", json={"top_n": 3})
        assert push.status_code == 200
        assert len(sent_bark) == 1
        assert "Top 3" in sent_bark[0]["title"]
        assert "医药ETF(512010)" in sent_bark[0]["body"]
        assert push.json()["entry"]["kind"] == "机会推荐"
