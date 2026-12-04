"""FastAPI application for Market Radar."""

from contextlib import asynccontextmanager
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
from .engine import RadarEngine
from .providers import MARKETS, PRESETS, fetch_bars, fetch_quote
from .recommend import score_item
from .store import Store
from .strategies import TEMPLATES, describe_rule, normalize_params, public_templates

STATIC_DIR = Path(__file__).with_name("static")
SESSION_COOKIE = "mr_session"
SESSION_MAX_AGE = 30 * 86400


def _sign_session(secret: str, issued_at: int) -> str:
    msg = f"admin:{issued_at}".encode()
    sig = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return f"{issued_at}.{sig}"


def _verify_session(secret: str, token: str) -> bool:
    if not token or "." not in token:
        return False
    ts_str, sig = token.split(".", 1)
    if not ts_str.isdigit():
        return False
    issued_at = int(ts_str)
    if time.time() - issued_at > SESSION_MAX_AGE or issued_at > time.time() + 300:
        return False
    expected = _sign_session(secret, issued_at).split(".", 1)[1]
    return hmac.compare_digest(sig, expected)


def create_app(
    config: Config | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    fetcher=fetch_quote,
    bars_fetcher=fetch_bars,
    worker: bool = True,
) -> FastAPI:
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        store = Store(config.data_dir / "radar.db")
        owned_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(15, read=20))
        engine = RadarEngine(store, config, client, fetcher=fetcher, bars_fetcher=bars_fetcher)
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

    def require_auth(request: Request):
        if not config.admin_password:
            return
        token = request.cookies.get(SESSION_COOKIE, "")
        if not _verify_session(config.session_secret, token):
            raise HTTPException(401, "请先登录")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/api/auth/status")
    async def auth_status(request: Request):
        required = bool(config.admin_password)
        authenticated = (not required) or _verify_session(
            config.session_secret, request.cookies.get(SESSION_COOKIE, "")
        )
        return {"auth_required": required, "authenticated": authenticated, "version": __version__}

    @app.post("/api/login")
    async def login(request: Request):
        if not config.admin_password:
            return {"ok": True}
        body = await request.json()
        password = str(body.get("password") or "")
        if not hmac.compare_digest(password, config.admin_password):
            raise HTTPException(401, "密码错误")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            SESSION_COOKIE,
            _sign_session(config.session_secret, int(time.time())),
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

    @app.get("/api/state")
    async def get_state(request: Request):
        require_auth(request)
        store: Store = app.state.store
        engine: RadarEngine = app.state.engine
        return {
            "version": __version__,
            "auth_required": bool(config.admin_password),
            "last_run_at": engine.last_run_at,
            "markets": MARKETS,
            "presets": PRESETS,
            "templates": public_templates(),
            "settings": store.get_settings(config.default_bark_url),
            "items": _enrich_items(store.list_items()),
            "rules": _rules_public(store.list_rules()),
            "history": store.list_history(80),
        }

    def _rules_public(rules: list[dict]) -> list[dict]:
        for r in rules:
            tpl = TEMPLATES.get(r["template"])
            r["template_name"] = tpl.name if tpl else r["template"]
            r["description"] = describe_rule(r["template"], r["params"])
        return rules

    @app.post("/api/items/{item_id}/rules")
    async def create_rule(item_id: int, request: Request):
        require_auth(request)
        store: Store = app.state.store
        if not store.get_item(item_id):
            raise HTTPException(404, "标的不存在")
        body = await request.json()
        template = str(body.get("template") or "")
        try:
            params = normalize_params(template, body.get("params"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"规则无效：{exc}") from None
        for existing in store.list_rules(item_id):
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
        require_auth(request)
        store: Store = app.state.store
        existing = store.get_rule(rule_id)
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
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"规则无效：{exc}") from None
        return _rules_public([rule])[0]

    @app.delete("/api/rules/{rule_id}")
    async def delete_rule(rule_id: int, request: Request):
        require_auth(request)
        if not app.state.store.delete_rule(rule_id):
            raise HTTPException(404, "规则不存在")
        return {"ok": True}

    @app.post("/api/backtest")
    async def backtest(request: Request):
        require_auth(request)
        body = await request.json()
        store: Store = app.state.store
        item = store.get_item(int(body.get("item_id") or 0))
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
        require_auth(request)
        body = await request.json()
        symbol = str(body.get("symbol") or "").strip()
        market = str(body.get("market") or "").strip()
        if not symbol:
            raise HTTPException(400, "请输入标的代码")
        if market not in MARKETS:
            raise HTTPException(400, "不支持的市场类型")
        try:
            item = app.state.store.create_item(body)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        return item

    @app.put("/api/items/{item_id}")
    async def update_item(item_id: int, request: Request):
        require_auth(request)
        body = await request.json()
        if "market" in body and body["market"] not in MARKETS:
            raise HTTPException(400, "不支持的市场类型")
        try:
            item = app.state.store.update_item(item_id, body)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        if not item:
            raise HTTPException(404, "标的不存在")
        return item

    @app.delete("/api/items/{item_id}")
    async def delete_item(item_id: int, request: Request):
        require_auth(request)
        if not app.state.store.delete_item(item_id):
            raise HTTPException(404, "标的不存在")
        return {"ok": True}

    @app.post("/api/refresh")
    async def refresh_now(request: Request):
        require_auth(request)
        result = await app.state.engine.run_cycle(force=True)
        return {
            **result,
            "items": _enrich_items(app.state.store.list_items()),
            "rules": _rules_public(app.state.store.list_rules()),
            "history": app.state.store.list_history(80),
            "last_run_at": app.state.engine.last_run_at,
        }

    @app.get("/api/recommendations")
    async def get_recommendations(request: Request):
        require_auth(request)
        return app.state.engine.get_cached_recommendations()

    @app.post("/api/recommendations/scan")
    async def scan_recommendations(request: Request):
        require_auth(request)
        return await app.state.engine.scan_recommendations(force=True)

    @app.post("/api/recommendations/push")
    async def push_recommendations(request: Request):
        require_auth(request)
        body = await request.json() if await request.body() else {}
        top_n = int(body.get("top_n") or 5)
        try:
            entry = await app.state.engine.push_recommendations(top_n=top_n)
            return {"ok": True, "entry": entry}
        except Exception as exc:
            raise HTTPException(400, f"推送推荐失败：{exc}") from None

    @app.post("/api/settings")
    async def save_settings(request: Request):
        require_auth(request)
        body = await request.json()
        try:
            saved = app.state.store.save_settings(body, config.default_bark_url)
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"设置无效：{exc}") from None
        return saved

    @app.post("/api/test-bark")
    async def test_bark(request: Request):
        require_auth(request)
        body = await request.json() if await request.body() else {}
        settings = app.state.store.get_settings(config.default_bark_url)
        bark_url = str(body.get("bark_url") or settings.get("bark_url") or "").strip()
        try:
            await app.state.engine.notifier.send(
                bark_url,
                title="🔔 Market Radar 测试推送",
                body="连接成功！你的 iPhone Bark 已就绪，后续行情与估值预警将通过此通道送达。",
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
            )
            return {"ok": True, "entry": entry}
        except Exception as exc:
            app.state.store.record_history(
                kind="测试推送",
                title="🔔 Market Radar 测试推送",
                body=str(exc),
                delivered=False,
                error=str(exc),
            )
            raise HTTPException(400, f"推送失败：{exc}") from None

    @app.post("/api/digest")
    async def send_digest_now(request: Request):
        require_auth(request)
        try:
            entry = await app.state.engine.send_digest()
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
