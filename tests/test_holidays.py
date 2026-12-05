from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from starlette.testclient import TestClient

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.engine import RadarEngine, is_market_open, market_status
from market_radar.holidays import (
    builtin_holidays,
    fetch_online_holidays,
    get_holiday_name,
    is_trading_day,
    market_trade_date,
    normalize_custom_holidays,
    parse_cn_holiday_payload,
    parse_hk_1823_payload,
    upcoming_holidays,
)
from market_radar.providers import Quote
from market_radar.store import Store

TZ_BJ = timezone(timedelta(hours=8))


def test_builtin_holidays_cn_hk_us_and_cross_year():
    # A-share 2026 National Day & Spring Festival
    assert get_holiday_name("cn", date(2026, 10, 1)) == "国庆节"
    assert get_holiday_name("cn", date(2026, 2, 16)) == "春节"
    assert get_holiday_name("cn", date(2026, 12, 1)) is None

    # HKEX 2026 Good Friday (algorithmic) & Lunar New Year
    assert get_holiday_name("hk", date(2026, 4, 3)) == "耶稣受难节"
    assert get_holiday_name("hk", date(2026, 4, 6)) == "复活节星期一"
    assert get_holiday_name("hk", date(2026, 2, 18)) == "农历新年"

    # US NYSE algorithmic holidays for 2026 & 2028
    us_2026 = builtin_holidays("us", 2026)
    assert us_2026[date(2026, 1, 1)] == "元旦"
    assert us_2026[date(2026, 1, 19)] == "马丁·路德·金纪念日"
    assert us_2026[date(2026, 4, 3)] == "耶稣受难日"
    assert us_2026[date(2026, 7, 3)] == "独立日"  # Jul 4 2026 is Saturday -> observed Friday
    assert us_2026[date(2026, 11, 26)] == "感恩节"
    assert us_2026[date(2026, 12, 25)] == "圣诞节"

    # Future year (2030) still works algorithmically for US
    us_2030 = builtin_holidays("us", 2030)
    assert date(2030, 11, 28) in us_2030  # 4th Thu of Nov 2030


def test_us_overnight_session_trade_date_mapping():
    # 2026-09-07 is US Labor Day (Monday).
    # Beijing time 2026-09-07 22:00 -> trade_date 2026-09-07 -> closed
    mon_night_bj = datetime(2026, 9, 7, 22, 0, tzinfo=TZ_BJ)
    assert market_trade_date("us", mon_night_bj) == date(2026, 9, 7)
    assert not is_market_open("us", mon_night_bj)

    # Beijing time 2026-09-08 02:00 belongs to Monday's US session -> still closed!
    tue_early_bj = datetime(2026, 9, 8, 2, 0, tzinfo=TZ_BJ)
    assert market_trade_date("us", tue_early_bj) == date(2026, 9, 7)
    assert not is_market_open("us", tue_early_bj)

    # Beijing time 2026-09-08 22:00 belongs to Tuesday's US session -> open!
    tue_night_bj = datetime(2026, 9, 8, 22, 0, tzinfo=TZ_BJ)
    assert is_market_open("us", tue_night_bj)

    # Turning off respect_holidays allows regular-hours check to pass
    assert is_market_open("us", tue_early_bj, respect_holidays=False)


def test_custom_holidays_parsing_validation_and_matching():
    parsed = normalize_custom_holidays({
        "all": "2026-12-10 临时休市, 2026-12-14~2026-12-15 年终维护",
        "cn": ["2026-11-11", "2026-11-11"],  # deduplicated
    })
    assert parsed["all"] == ["2026-12-10 临时休市", "2026-12-14~2026-12-15 年终维护"]
    assert parsed["cn"] == ["2026-11-11"]

    assert get_holiday_name("us", date(2026, 12, 10), parsed) == "临时休市"
    assert get_holiday_name("hk", date(2026, 12, 15), parsed) == "年终维护"
    assert get_holiday_name("cn", date(2026, 11, 11), parsed) == "自定义休市"
    assert get_holiday_name("us", date(2026, 11, 11), parsed) is None

    assert not is_trading_day("cn", date(2026, 11, 11), parsed)
    assert is_trading_day("us", date(2026, 11, 11), parsed)

    with pytest.raises(ValueError):
        normalize_custom_holidays({"cn": ["2026/10/01"]})
    with pytest.raises(ValueError):
        normalize_custom_holidays({"cn": ["2026-10-10~2026-10-01"]})
    with pytest.raises(ValueError):
        normalize_custom_holidays({"cn": ["2026-01-01~2026-03-01"]})  # > 31 days


def test_market_status_and_upcoming_holidays():
    # 2026-10-01 10:00 Beijing -> CN & HK holiday, US not open
    oct1 = datetime(2026, 10, 1, 10, 0, tzinfo=TZ_BJ)
    st_cn = market_status("cn", oct1)
    assert not st_cn["open"]
    assert st_cn["holiday"] == "国庆节"
    assert "国庆节" in st_cn["reason"]

    # 2026-12-01 10:30 Beijing -> CN open
    tue = datetime(2026, 12, 1, 10, 30, tzinfo=TZ_BJ)
    st_open = market_status("cn", tue)
    assert st_open["open"]
    assert st_open["reason"] == "交易中"

    up = upcoming_holidays(("cn", "us"), date(2026, 11, 20), days=45)
    assert any(h["market"] == "us" and h["name"] == "感恩节" for h in up)
    assert any(h["market"] == "us" and h["name"] == "圣诞节" for h in up)


@pytest.mark.asyncio
async def test_engine_skips_polling_and_digest_on_holidays(tmp_path):
    pushes = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(req.read().decode())
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    async def fake_fetcher(client, symbol, market):
        return Quote(symbol, market, "沪深300ETF", price=4.0, change_pct=0.5, currency="CNY")

    async def fake_bars_fetcher(client, symbol, market, days):
        return []

    store = Store(tmp_path / "radar.db")
    store.save_settings({
        "bark_url": "https://api.day.app/demoKey",
        "digest_times": ["10:00"],
        "digest_enabled": True,
        "respect_market_hours": True,
        "respect_holidays": True,
        "skip_digest_on_holidays": True,
    })
    store.create_item({"symbol": "510300", "market": "cn", "name": "沪深300ETF"})

    config = Config(data_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
        engine = RadarEngine(store, config, client, fetcher=fake_fetcher, bars_fetcher=fake_bars_fetcher)

        # 2026-10-01 10:05 Beijing (National Day holiday) -> polling skipped
        oct1_1005 = datetime(2026, 10, 1, 10, 5, tzinfo=TZ_BJ)
        res = await engine.run_cycle(force=False, now_dt=oct1_1005)
        assert res["checked"] == 0

        # Scheduled digest also skipped on holiday when only CN items exist
        sent = await engine.check_scheduled_digest(now_dt=oct1_1005)
        assert sent is False
        assert len(pushes) == 0

        # Force refresh still works on holidays
        res_force = await engine.run_cycle(force=True, now_dt=oct1_1005)
        assert res_force["checked"] == 1

        # Normal trading day (2026-12-01 10:05 Beijing) -> polling & digest both run
        tue_1005 = datetime(2026, 12, 1, 10, 5, tzinfo=TZ_BJ)
        res_normal = await engine.run_cycle(force=False, now_dt=tue_1005)
        assert res_normal["checked"] == 1
        sent_normal = await engine.check_scheduled_digest(now_dt=tue_1005)
        assert sent_normal is True
        assert len(pushes) == 1

        # If skip_digest_on_holidays is disabled, digest runs even on holiday
        store.save_settings({"skip_digest_on_holidays": False})
        sent_forced = await engine.check_scheduled_digest(now_dt=oct1_1005)
        assert sent_forced is True
        assert len(pushes) == 2

    store.close()


def test_api_state_and_custom_holidays_settings(tmp_path):
    config = Config(data_dir=tmp_path)
    app = create_app(config, worker=False)
    with TestClient(app) as client:
        st = client.get("/api/state")
        assert st.status_code == 200
        data = st.json()
        assert "market_status" in data
        assert set(data["market_status"].keys()) == set(data["markets"].keys())
        assert "upcoming_holidays" in data
        assert data["settings"]["respect_holidays"] is True
        assert data["settings"]["skip_digest_on_holidays"] is True

        # Save valid custom holidays
        resp = client.post(
            "/api/settings",
            json={
                "respect_holidays": True,
                "skip_digest_on_holidays": False,
                "custom_holidays": {
                    "cn": ["2026-12-18 特别休市"],
                    "all": ["2026-12-20~2026-12-21"],
                },
            },
        )
        assert resp.status_code == 200
        saved = resp.json()
        assert saved["skip_digest_on_holidays"] is False
        assert saved["custom_holidays"]["cn"] == ["2026-12-18 特别休市"]
        assert saved["custom_holidays"]["all"] == ["2026-12-20~2026-12-21"]

        # Reject invalid custom holiday format
        bad = client.post(
            "/api/settings",
            json={"custom_holidays": {"cn": ["not-a-date"]}},
        )
        assert bad.status_code == 400


def test_parse_online_cn_and_hk_payloads():
    cn_parsed = parse_cn_holiday_payload({
        "year": 2028,
        "days": [
            {"name": "春节", "date": "2028-01-26", "isOffDay": True},
            {"name": "春节", "date": "2028-01-22", "isOffDay": False},  # make-up workday ignored
        ],
    })
    assert cn_parsed == {"2028-01-26": "春节"}

    hk_parsed = parse_hk_1823_payload(
        {
            "vcalendar": [
                {
                    "vevent": [
                        {
                            "dtstart": ["20280126", {"value": "DATE"}],
                            "dtend": ["20280129", {"value": "DATE"}],
                            "summary": "農曆年初一至初三",
                        },
                        {
                            "dtstart": ["20250101", {"value": "DATE"}],
                            "dtend": ["20250102", {"value": "DATE"}],
                            "summary": "一月一日",
                        },
                    ]
                }
            ]
        },
        year_min=2028,
        year_max=2029,
    )
    assert hk_parsed == {
        "2028-01-26": "農曆年初一至初三",
        "2028-01-27": "農曆年初一至初三",
        "2028-01-28": "農曆年初一至初三",
    }


@pytest.mark.asyncio
async def test_fetch_online_holidays_and_engine_sync_cache(tmp_path):
    def handler(req: httpx.Request):
        url = str(req.url)
        if "2028.json" in url:
            return httpx.Response(
                200,
                json={
                    "year": 2028,
                    "days": [
                        {"name": "春节", "date": "2028-01-26", "isOffDay": True},
                        {"name": "春节", "date": "2028-01-27", "isOffDay": True},
                    ],
                },
            )
        if "2029.json" in url:
            return httpx.Response(404)  # next year not published yet
        if "1823.gov.hk" in url:
            return httpx.Response(
                200,
                json={
                    "vcalendar": [
                        {
                            "vevent": [
                                {
                                    "dtstart": ["20280126", {"value": "DATE"}],
                                    "dtend": ["20280127", {"value": "DATE"}],
                                    "summary": "農曆年初一",
                                }
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        fetched = await fetch_online_holidays(client, 2028)
        assert fetched["cn"]["ok"] is True
        assert fetched["cn"]["entries"]["2028-01-26"] == "春节"
        assert fetched["hk"]["ok"] is True
        assert fetched["hk"]["entries"]["2028-01-26"] == "農曆年初一"

        store = Store(tmp_path / "sync.db")
        config = Config(data_dir=tmp_path)
        engine = RadarEngine(store, config, client)
        res = await engine.sync_holidays(
            force=True, now_dt=datetime(2028, 1, 10, 10, 0, tzinfo=TZ_BJ)
        )
        assert res["ok"] is True
        assert res["results"]["cn"]["synced_count"] == 2
        assert res["results"]["hk"]["synced_count"] == 1

        # 2028-01-26 (Wednesday) is not in hardcoded 2025-2027 schedules,
        # but is now recognized via SQLite synced cache!
        synced = store.get_synced_holidays()
        jan26 = datetime(2028, 1, 26, 10, 30, tzinfo=TZ_BJ)
        assert not is_market_open("cn", jan26, synced_holidays=synced)
        assert get_holiday_name("cn", date(2028, 1, 26), synced_holidays=synced) == "春节"
        assert get_holiday_name("hk", date(2028, 1, 26), synced_holidays=synced) == "農曆年初一"

        # Weekly auto-sync skips when recently synced
        did_sync = await engine.maybe_sync_holidays(
            now_dt=datetime(2028, 1, 10, 10, 5, tzinfo=TZ_BJ)
        )
        assert did_sync is False

        # On error, previously cached holidays remain intact
        store.record_holiday_sync_error("cn", "timeout")
        assert store.get_synced_holidays()["cn"]["2028-01-26"] == "春节"
        assert store.get_holiday_sync_meta()["cn"]["error"] == "timeout"
        store.close()


def test_api_holidays_sync_endpoint(tmp_path):
    async def fake_holiday_fetcher(client, cur_year):
        return {
            "cn": {
                "ok": True,
                "entries": {f"{cur_year}-05-01": "劳动节"},
                "source": "holiday-cn",
                "year_min": cur_year,
                "year_max": cur_year + 1,
                "error": "",
            },
            "hk": {
                "ok": True,
                "entries": {f"{cur_year}-07-01": "香港回歸紀念日"},
                "source": "hk-1823",
                "year_min": cur_year,
                "year_max": cur_year + 1,
                "error": "",
            },
        }

    config = Config(data_dir=tmp_path)
    app = create_app(config, holiday_fetcher=fake_holiday_fetcher, worker=False)
    with TestClient(app) as client:
        resp = client.post("/api/holidays/sync")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["holiday_sync"]["cn"]["count"] == 1
        assert body["holiday_sync"]["hk"]["count"] == 1
        assert "market_status" in body
        assert "upcoming_holidays" in body


@pytest.mark.asyncio
async def test_scheduled_digest_filters_out_closed_markets_in_mixed_watchlist(tmp_path):
    pushes = []
    fetched_symbols = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(req.read().decode())
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    async def fake_fetcher(client, symbol, market):
        fetched_symbols.append((symbol, market))
        name = "沪深300ETF" if market == "cn" else "纳指QQQ"
        return Quote(symbol, market, name, price=100.0, change_pct=1.2, currency="CNY" if market == "cn" else "USD")

    async def fake_bars_fetcher(client, symbol, market, days):
        return []

    store = Store(tmp_path / "mixed.db")
    store.save_settings({
        "bark_url": "https://api.day.app/demoKey",
        "digest_times": ["08:00"],
        "digest_enabled": True,
        "skip_digest_on_holidays": True,
    })
    store.create_item({"symbol": "510300", "market": "cn", "name": "沪深300ETF"})
    store.create_item({"symbol": "QQQ", "market": "us", "name": "纳指QQQ"})

    config = Config(data_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
        engine = RadarEngine(store, config, client, fetcher=fake_fetcher, bars_fetcher=fake_bars_fetcher)

        # 2026-10-01 (Thursday): CN is closed (National Day), US is open.
        oct1_0805 = datetime(2026, 10, 1, 8, 5, tzinfo=TZ_BJ)
        sent = await engine.check_scheduled_digest(now_dt=oct1_0805)
        assert sent is True
        assert fetched_symbols == [("QQQ", "us")]  # CN quote fetch was skipped!
        assert len(pushes) == 1
        history = store.list_history(5)
        body = history[0]["body"]
        assert "纳指QQQ" in body
        assert "沪深300ETF" not in body
        assert "已跳过今日休市：A股(国庆节)" in body

        # Manual send_digest still includes all enabled items regardless of holiday
        fetched_symbols.clear()
        entry = await engine.send_digest(now_dt=oct1_0805)
        assert {m for _, m in fetched_symbols} == {"cn", "us"}
        assert "沪深300ETF" in entry["body"]
        assert "纳指QQQ" in entry["body"]

    store.close()

