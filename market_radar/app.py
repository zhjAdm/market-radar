"""FastAPI application for Market Radar."""

from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

from . import __version__
from .backtest import run_backtest
from .config import Config
from .engine import RadarEngine, market_status
from .holidays import fetch_online_holidays, upcoming_holidays
from .providers import MARKETS, PRESETS, fetch_bars, fetch_quote
from .recommend import score_item
from .store import Store
from .strategies import TEMPLATES, describe_rule, normalize_params, public_templates

STATIC_DIR = Path(__file__).with_name("static")
SESSION_COOKIE = "mr_session"
SESSION_MAX_AGE = 30 * 86400


def _sign_session(secret: str, user_id: int, issued_at: int) -> str:
    msg = f"u:{int(user_id)}:{int(issued_at)}".encode()
    sig = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return f"{int(user_id)}:{int(issued_at)}.{sig}"


def _verify_session(secret: str, token: str) -> int | None:
    if not token or "." not in token:
        return None
    head, sig = token.split(".", 1)
    if ":" not in head:
        return None
    uid_str, ts_str = head.split(":", 1)
    if not (uid_str.isdigit() and ts_str.isdigit()):
        return None
    uid = int(uid_str)
    issued_at = int(ts_str)
    if time.time() - issued_at > SESSION_MAX_AGE or issued_at > time.time() + 300:
        return None
    expected = _sign_session(secret, uid, issued_at).split(".", 1)[1]
    if not hmac.compare_digest(sig, expected):
        return None
    return uid


def create_app(
    config: Config | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    fetcher=fetch_quote,
    bars_fetcher=fetch_bars,
    holiday_fetcher=fetch_online_holidays,
    worker: bool = True,
) -> FastAPI:
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        store = Store(config.data_dir / "radar.db")
        store.ensure_admin()
        owned_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(15, read=20))
        engine = RadarEngine(
            store,
            config,
            client,
            fetcher=fetcher,
            bars_fetcher=bars_fetcher,
            holiday_fetcher=holiday_fetcher,
        )
        app.state.config = config
        app.state.store = store
        app.state.engine = engine
        if worker:
            engine.start()
        try:
            yield
        finally:
            await engine.stop()
            if owned_client:
                await client.aclose()
            store.close()

    app = FastAPI(
        title="Market Radar",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def current_user_or_none(request: Request) -> dict | None:
        store: Store = app.state.store
        if not store.auth_required(config.admin_password):
            return store.get_user(1)
        token = request.cookies.get(SESSION_COOKIE, "")
        uid = _verify_session(config.session_secret, token)
        if uid is None:
            return None
        user = store.get_user(uid)
        if not user or not user["enabled"]:
            return None
        return user

    def require_auth(request: Request) -> dict:
        user = current_user_or_none(request)
        if not user:
            raise HTTPException(401, "请先登录")
        return user

    def require_admin(request: Request) -> dict:
        user = require_auth(request)
        if user["role"] != "admin":
            raise HTTPException(403, "需要管理员权限")
        return user

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/api/auth/status")
    async def auth_status(request: Request):
        store: Store = app.state.store
        required = store.auth_required(config.admin_password)
        user = current_user_or_none(request)
        return {
            "auth_required": required,
            "authenticated": user is not None,
            "user": user,
            "version": __version__,
        }

    @app.post("/api/login")
    async def login(request: Request):
        store: Store = app.state.store
        if not store.auth_required(config.admin_password):
            return {"ok": True, "user": store.get_user(1)}
        body = await request.json()
        username = str(body.get("username") or "admin").strip() or "admin"
        password = str(body.get("password") or "")
        user = store.verify_login(username, password, env_admin_password=config.admin_password)
        if not user:
            raise HTTPException(401, "用户名或密码错误")
        resp = JSONResponse({"ok": True, "user": user})
        resp.set_cookie(
            SESSION_COOKIE,
            _sign_session(config.session_secret, user["id"], int(time.time())),
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto") == "https",
        )
        return resp

    @app.post("/api/logout")
    async def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.post("/api/me/password")
    async def change_my_password(request: Request):
        user = require_auth(request)
        body = await request.json()
        old_pwd = str(body.get("old_password") or "")
        new_pwd = str(body.get("new_password") or "")
        try:
            app.state.store.change_own_password(
                user["id"], old_pwd, new_pwd, env_admin_password=config.admin_password
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True}

    # --- Admin user management ---

    @app.get("/api/users")
    async def list_users(request: Request):
        require_admin(request)
        return {"users": app.state.store.list_users()}

    @app.post("/api/users")
    async def create_user(request: Request):
        require_admin(request)
        body = await request.json()
        try:
            created = app.state.store.create_user(
                body.get("username") or "",
                body.get("password") or "",
                role=str(body.get("role") or "user"),
                enabled=bool(body.get("enabled", True)),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return created

    @app.put("/api/users/{uid}")
    async def update_user(uid: int, request: Request):
        admin = require_admin(request)
        body = await request.json()
        if uid == admin["id"] and body.get("enabled") is False:
            raise HTTPException(400, "不能禁用当前登录的管理员账号")
        try:
            updated = app.state.store.update_user(
                uid,
                password=body.get("password"),
                role=body.get("role"),
                enabled=body.get("enabled") if "enabled" in body else None,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not updated:
            raise HTTPException(404, "用户不存在")
        return updated

    @app.delete("/api/users/{uid}")
    async def delete_user(uid: int, request: Request):
        admin = require_admin(request)
        if uid == admin["id"]:
            raise HTTPException(400, "不能删除当前登录的管理员账号")
        try:
            deleted = app.state.store.delete_user(uid)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not deleted:
            raise HTTPException(404, "用户不存在")
        return {"ok": True}

    def _enrich_items(items: list[dict]) -> list[dict]:
        for it in items:
            try:
                snap = json.loads(it.get("last_indicators") or "{}")
            except ValueError:
                snap = {}
            it["recommendation"] = score_item(
                it.get("last_percentile"), snap, it.get("last_change_pct")
            )
        return items

    def _holiday_view(store: Store, engine: RadarEngine, settings: dict) -> dict:
        now_dt = datetime.now(engine.tz)
        custom_holidays = settings.get("custom_holidays")
        synced_holidays = store.get_synced_holidays()
        respect_holidays = bool(settings.get("respect_holidays", True))
        return {
            "market_status": {
                m: market_status(
                    m,
                    now_dt,
                    custom_holidays=custom_holidays,
                    respect_holidays=respect_holidays,
                    synced_holidays=synced_holidays,
                )
                for m in MARKETS
            },
            "upcoming_holidays": upcoming_holidays(
                ("cn", "hk", "us"),
                now_dt.date(),
                days=90,
                custom_holidays=custom_holidays,
                synced_holidays=synced_holidays,
            ),
            "holiday_sync": store.get_holiday_sync_meta(),
        }

    @app.get("/api/state")
    async def get_state(request: Request):
        user = require_auth(request)
        uid = user["id"]
        store: Store = app.state.store
        engine: RadarEngine = app.state.engine
        settings = store.get_settings(config.default_bark_url, user_id=uid)
        return {
            "version": __version__,
            "auth_required": store.auth_required(config.admin_password),
            "current_user": user,
            "users": store.list_users() if user["role"] == "admin" else [],
            "last_run_at": engine.last_run_at,
            "markets": MARKETS,
            **_holiday_view(store, engine, settings),
            "presets": PRESETS,
            "templates": public_templates(),
            "settings": settings,
            "items": _enrich_items(store.list_items(user_id=uid)),
            "rules": _rules_public(store.list_rules(user_id=uid)),
            "history": store.list_history(80, user_id=uid),
        }

    @app.post("/api/holidays/sync")
    async def sync_holidays_now(request: Request):
        user = require_admin(request)
        store: Store = app.state.store
        engine: RadarEngine = app.state.engine
        res = await engine.sync_holidays(force=True)
        settings = store.get_settings(config.default_bark_url, user_id=user["id"])
        return {
            **res,
            **_holiday_view(store, engine, settings),
        }

    def _rules_public(rules: list[dict]) -> list[dict]:
        for r in rules:
            tpl = TEMPLATES.get(r["template"])
            r["template_name"] = tpl.name if tpl else r["template"]
            r["description"] = describe_rule(r["template"], r["params"])
        return rules

    @app.post("/api/items/{item_id}/rules")
    async def create_rule(item_id: int, request: Request):
        user = require_auth(request)
        store: Store = app.state.store
        if not store.get_item(item_id, user_id=user["id"]):
            raise HTTPException(404, "标的不存在")
        body = await request.json()
        template = str(body.get("template") or "")
        try:
            params = normalize_params(template, body.get("params"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"规则无效：{exc}") from None
        for existing in store.list_rules(item_id, user_id=user["id"]):
            if existing["template"] == template and existing["params"] == params:
                raise HTTPException(400, "已存在相同参数的该策略，无需重复添加")
        try:
            rule = store.create_rule(
                item_id,
                template,
                params,
                enabled=bool(body.get("enabled", True)),
                cooldown_minutes=int(body.get("cooldown_minutes") or 240),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"规则无效：{exc}") from None
        return _rules_public([rule])[0]

    @app.put("/api/rules/{rule_id}")
    async def update_rule(rule_id: int, request: Request):
        user = require_auth(request)
        store: Store = app.state.store
        existing = store.get_rule(rule_id, user_id=user["id"])
        if not existing:
            raise HTTPException(404, "规则不存在")
        body = await request.json()
        try:
            params = normalize_params(existing["template"], body["params"]) if "params" in body else None
            rule = store.update_rule(
                rule_id,
                params=params,
                enabled=bool(body["enabled"]) if "enabled" in body else None,
                cooldown_minutes=int(body["cooldown_minutes"]) if body.get("cooldown_minutes") else None,
                user_id=user["id"],
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"规则无效：{exc}") from None
        return _rules_public([rule])[0]

    @app.delete("/api/rules/{rule_id}")
    async def delete_rule(rule_id: int, request: Request):
        user = require_auth(request)
        if not app.state.store.delete_rule(rule_id, user_id=user["id"]):
            raise HTTPException(404, "规则不存在")
        return {"ok": True}

    @app.post("/api/backtest")
    async def backtest(request: Request):
        user = require_auth(request)
        body = await request.json()
        store: Store = app.state.store
        item = store.get_item(int(body.get("item_id") or 0), user_id=user["id"])
        if not item:
            raise HTTPException(404, "标的不存在")
        template = str(body.get("template") or "")
        try:
            params = normalize_params(template, body.get("params"))
            fee = max(0.0, min(1.0, float(body.get("fee_pct", 0.05))))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        bars = await app.state.engine.history.get_bars(item["symbol"], item["market"])
        if not bars:
            raise HTTPException(400, "暂时无法获取该标的的历史日线，请稍后再试")
        try:
            return run_backtest(template, bars, params, fee_pct=fee)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/items")
    async def create_item(request: Request):
        user = require_auth(request)
        body = await request.json()
        symbol = str(body.get("symbol") or "").strip()
        market = str(body.get("market") or "").strip()
        if not symbol:
            raise HTTPException(400, "请输入标的代码")
        if market not in MARKETS:
            raise HTTPException(400, "不支持的市场类型")
        try:
            item = app.state.store.create_item(body, user_id=user["id"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        return item

    @app.put("/api/items/{item_id}")
    async def update_item(item_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        if "market" in body and body["market"] not in MARKETS:
            raise HTTPException(400, "不支持的市场类型")
        try:
            item = app.state.store.update_item(item_id, body, user_id=user["id"])
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        if not item:
            raise HTTPException(404, "标的不存在")
        return item

    @app.delete("/api/items/{item_id}")
    async def delete_item(item_id: int, request: Request):
        user = require_auth(request)
        if not app.state.store.delete_item(item_id, user_id=user["id"]):
            raise HTTPException(404, "标的不存在")
        return {"ok": True}

    @app.post("/api/refresh")
    async def refresh_now(request: Request):
        user = require_auth(request)
        uid = user["id"]
        result = await app.state.engine.run_cycle(force=True, user_id=uid)
        return {
            **result,
            "items": _enrich_items(app.state.store.list_items(user_id=uid)),
            "rules": _rules_public(app.state.store.list_rules(user_id=uid)),
            "history": app.state.store.list_history(80, user_id=uid),
            "last_run_at": app.state.engine.last_run_at,
        }

    @app.get("/api/recommendations")
    async def get_recommendations(request: Request):
        user = require_auth(request)
        return app.state.engine.get_cached_recommendations(user_id=user["id"])

    @app.post("/api/recommendations/scan")
    async def scan_recommendations(request: Request):
        user = require_auth(request)
        return await app.state.engine.scan_recommendations(force=True, user_id=user["id"])

    @app.post("/api/recommendations/push")
    async def push_recommendations(request: Request):
        user = require_auth(request)
        body = await request.json() if await request.body() else {}
        top_n = int(body.get("top_n") or 5)
        try:
            entry = await app.state.engine.push_recommendations(top_n=top_n, user_id=user["id"])
            return {"ok": True, "entry": entry}
        except Exception as exc:
            raise HTTPException(400, f"推送推荐失败：{exc}") from None

    @app.post("/api/settings")
    async def save_settings(request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            saved = app.state.store.save_settings(
                body,
                config.default_bark_url,
                user_id=user["id"],
                allow_system=(user["role"] == "admin"),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"设置无效：{exc}") from None
        return saved

    @app.post("/api/test-bark")
    async def test_bark(request: Request):
        user = require_auth(request)
        uid = user["id"]
        body = await request.json() if await request.body() else {}
        settings = app.state.store.get_settings(config.default_bark_url, user_id=uid)
        bark_url = str(body.get("bark_url") or settings.get("bark_url") or "").strip()
        try:
            await app.state.engine.notifier.send(
                bark_url,
                title="🔔 Market Radar 测试推送",
                body=f"连接成功！用户 {user['username']} 的 iPhone Bark 已就绪，后续行情与估值预警将通过此通道送达。",
                group="测试推送",
                level="active",
                sound=settings.get("bark_sound", "minuet"),
                icon=settings.get("bark_icon", ""),
            )
            entry = app.state.store.record_history(
                kind="测试推送",
                title="🔔 Market Radar 测试推送",
                body="测试推送发送成功",
                delivered=True,
                user_id=uid,
            )
            return {"ok": True, "entry": entry}
        except Exception as exc:
            app.state.store.record_history(
                kind="测试推送",
                title="🔔 Market Radar 测试推送",
                body=str(exc),
                delivered=False,
                error=str(exc),
                user_id=uid,
            )
            raise HTTPException(400, f"推送失败：{exc}") from None

    @app.post("/api/digest")
    async def send_digest_now(request: Request):
        user = require_auth(request)
        try:
            entry = await app.state.engine.send_digest(user_id=user["id"])
            return {"ok": True, "entry": entry}
        except Exception as exc:
            raise HTTPException(400, f"发送简报失败：{exc}") from None

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    return app
