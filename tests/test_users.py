from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time

import httpx
import pytest
from starlette.testclient import TestClient

from market_radar.app import create_app
from market_radar.config import Config
from market_radar.engine import RadarEngine
from market_radar.providers import Quote
from market_radar.store import Store

TZ_BJ = timezone(timedelta(hours=8))


def test_legacy_single_user_db_migrates_to_admin(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE watchlist (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            market TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        );
        CREATE TABLE alert_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER,
            symbol TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            delivered INTEGER NOT NULL DEFAULT 1,
            error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO settings(key, value) VALUES('bark_url', ?)",
        (json.dumps("https://api.day.app/legacyKey"),),
    )
    conn.execute(
        "INSERT INTO watchlist(symbol, market, name, enabled, created_at) VALUES('510300', 'cn', '沪深300ETF', 1, ?)",
        (time.time(),),
    )
    conn.execute(
        "INSERT INTO alert_history(kind, title, body, created_at) VALUES('价格预警', 'Old', 'Body', ?)",
        (time.time(),),
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    admin = store.get_user(1)
    assert admin is not None and admin["username"] == "admin" and admin["role"] == "admin"
    assert store.get_settings(user_id=1)["bark_url"] == "https://api.day.app/legacyKey"
    assert len(store.list_items(user_id=1)) == 1
    assert len(store.list_history(user_id=1)) == 1
    store.close()


@pytest.mark.asyncio
async def test_engine_deduplicates_quotes_and_isolates_user_pushes_and_digests(tmp_path):
    pushes: list[dict] = []
    fetch_calls: list[tuple[str, str]] = []

    def http_handler(req: httpx.Request):
        if str(req.url).endswith("/push"):
            pushes.append(json.loads(req.read().decode()))
            return httpx.Response(200, json={"code": 200})
        return httpx.Response(404)

    async def fake_fetcher(client, symbol, market):
        fetch_calls.append((symbol, market))
        return Quote(symbol, market, "沪深300ETF", price=3.70, change_pct=-1.5, currency="CNY", percentile=15.0)

    async def fake_bars_fetcher(client, symbol, market, days):
        return []

    store = Store(tmp_path / "multi.db")
    alice = store.create_user("alice", "alice123", role="user")

    store.save_settings(
        {"bark_url": "https://api.day.app/adminKey", "digest_times": ["08:00"], "digest_enabled": True},
        user_id=1,
    )
    store.save_settings(
        {"bark_url": "https://api.day.app/aliceKey", "digest_times": ["09:00"], "digest_enabled": True},
        user_id=alice["id"],
    )

    # Both users watch 510300 with different thresholds:
    # admin triggers price_below (3.70 <= 3.80); alice triggers price_below (3.70 <= 3.75)
    store.create_item({"symbol": "510300", "market": "cn", "price_below": 3.80}, user_id=1)
    store.create_item({"symbol": "510300", "market": "cn", "price_below": 3.75}, user_id=alice["id"])

    config = Config(data_dir=tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as client:
        engine = RadarEngine(store, config, client, fetcher=fake_fetcher, bars_fetcher=fake_bars_fetcher)

        res = await engine.run_cycle(force=True)
        assert res["checked"] == 2
        assert res["triggered"] == 2
        # Upstream quote was fetched ONLY ONCE for both users!
        assert fetch_calls == [("510300", "cn")]
        assert {p["device_key"] for p in pushes} == {"adminKey", "aliceKey"}
        assert len(store.list_history(user_id=1)) == 1
        assert len(store.list_history(user_id=alice["id"])) == 1

        # Scheduled digests respect each user's own digest_times independently
        pushes.clear()
        tue_0805 = datetime(2026, 12, 1, 8, 5, tzinfo=TZ_BJ)
        assert await engine.check_scheduled_digest(now_dt=tue_0805) is True
        assert [p["device_key"] for p in pushes] == ["adminKey"]

        pushes.clear()
        tue_0905 = datetime(2026, 12, 1, 9, 5, tzinfo=TZ_BJ)
        assert await engine.check_scheduled_digest(now_dt=tue_0905) is True
        assert [p["device_key"] for p in pushes] == ["aliceKey"]

        # Disabling alice excludes her items from global polling
        store.update_user(alice["id"], enabled=False)
        fetch_calls.clear()
        res_after_disable = await engine.run_cycle(force=True)
        assert res_after_disable["checked"] == 1

    store.close()


def test_api_multi_user_auth_isolation_and_admin_management(tmp_path):
    async def fake_fetcher(client, symbol, market):
        return Quote(symbol, market, "测试标的", price=10.0, change_pct=1.0, currency="CNY")

    config = Config(data_dir=tmp_path, admin_password="admin-secret")
    app = create_app(config, fetcher=fake_fetcher, worker=False)

    with TestClient(app) as admin_cli, TestClient(app) as alice_cli:
        # Admin logs in (compatible with omitting username -> defaults to admin)
        assert admin_cli.post("/api/login", json={"password": "admin-secret"}).status_code == 200

        # Admin creates alice & adds an item for admin
        created_u = admin_cli.post(
            "/api/users",
            json={"username": "alice", "password": "alice-password", "role": "user"},
        )
        assert created_u.status_code == 200
        alice_id = created_u.json()["id"]

        admin_item = admin_cli.post(
            "/api/items", json={"symbol": "510300", "market": "cn", "name": "管理员自选"}
        )
        assert admin_item.status_code == 200
        admin_item_id = admin_item.json()["id"]

        # Admin sets global poll_interval_seconds = 120
        assert admin_cli.post("/api/settings", json={"poll_interval_seconds": 120}).status_code == 200

        # Alice logs in
        assert alice_cli.get("/api/state").status_code == 401
        login_alice = alice_cli.post(
            "/api/login", json={"username": "alice", "password": "alice-password"}
        )
        assert login_alice.status_code == 200
        assert login_alice.json()["user"]["username"] == "alice"

        # Alice sees empty watchlist (isolated from admin) and cannot touch admin's item
        st_alice = alice_cli.get("/api/state").json()
        assert st_alice["current_user"]["username"] == "alice"
        assert st_alice["items"] == []
        assert st_alice["users"] == []
        assert alice_cli.put(f"/api/items/{admin_item_id}", json={"name": "hack"}).status_code == 404
        assert alice_cli.delete(f"/api/items/{admin_item_id}").status_code == 404

        # Alice cannot access admin endpoints
        assert alice_cli.get("/api/users").status_code == 403
        assert alice_cli.post("/api/holidays/sync").status_code == 403

        # Alice can save her own bark_url, but her attempt to change global poll_interval is ignored
        s_alice = alice_cli.post(
            "/api/settings",
            json={"bark_url": "https://api.day.app/aliceOnly", "poll_interval_seconds": 15},
        )
        assert s_alice.status_code == 200
        assert s_alice.json()["bark_url"] == "https://api.day.app/aliceOnly"
        assert s_alice.json()["poll_interval_seconds"] == 120  # unchanged!

        # Admin's bark_url is unaffected
        assert admin_cli.get("/api/state").json()["settings"]["bark_url"] == ""

        # Alice changes her own password
        assert alice_cli.post(
            "/api/me/password",
            json={"old_password": "alice-password", "new_password": "alice-new-pass"},
        ).status_code == 200
        assert alice_cli.post("/api/logout").status_code == 200
        assert alice_cli.post(
            "/api/login", json={"username": "alice", "password": "alice-password"}
        ).status_code == 401
        assert alice_cli.post(
            "/api/login", json={"username": "alice", "password": "alice-new-pass"}
        ).status_code == 200

        # Admin cannot delete self, but can delete alice
        assert admin_cli.delete("/api/users/1").status_code == 400
        assert admin_cli.delete(f"/api/users/{alice_id}").status_code == 200
        assert alice_cli.get("/api/state").status_code == 401
