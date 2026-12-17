"""FastAPI application for Market Radar."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
import re
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx

from . import __version__
from .backtest import run_backtest
from .brain import BrainScheduler, BrainStore, build_brain_router
from .config import Config
from .forward import maintenance, tracking_router
from .engine import RadarEngine, market_status
from .holidays import fetch_online_holidays, upcoming_holidays
from .providers import (
    MARKETS,
    PRESETS,
    configure_cn_provider,
    fetch_bars,
    fetch_intraday_series,
    fetch_quote,
)
from .quant import (
    QuantRepository,
    SnapshotStore,
    build_controlled_sample_snapshot,
    build_quant_router,
    build_v02_etf_rotation_snapshot,
    build_v03_ashare_multifactor_bundle,
)
from .recommend import (
    advise_holding_action,
    advise_watchlist_action,
    build_recovery_plan_state,
    diagnose_losing_holding,
    enrich_intraday_snapshot,
    evaluate_intraday_t,
    evaluate_open_t_trades,
    evaluate_recovery_plan,
    score_item,
    simulate_averaging_down,
)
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
    llm_client_factory=None,
    worker: bool = True,
) -> FastAPI:
    config = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config.data_dir.mkdir(parents=True, exist_ok=True)
        store = Store(config.data_dir / "radar.db")
        store.ensure_admin()
        owned_client = http_client is None
        client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=30.0),
            limits=httpx.Limits(max_connections=120, max_keepalive_connections=30, keepalive_expiry=30.0),
        )
        em_proxy_client = configure_cn_provider(
            source=config.cn_data_source,
            proxy_url=config.cn_http_proxy,
        )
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
        quant_snapshots = SnapshotStore(config.data_dir / "snapshots")
        existing_snaps = {s["snapshot_id"] for s in quant_snapshots.list_snapshots()}
        if "v01b_controlled_sample_2026q2" not in existing_snaps:
            quant_snapshots.save(build_controlled_sample_snapshot(), overwrite=True)
        if "v02_etf_rotation_sample_2026h1" not in existing_snaps:
            quant_snapshots.save(build_v02_etf_rotation_snapshot(), overwrite=True)
        if "v03_ashare_multifactor_sample_2026h1" not in existing_snaps:
            v3_snap, _, _ = build_v03_ashare_multifactor_bundle()
            quant_snapshots.save(v3_snap, overwrite=True)
        quant_repo = QuantRepository(config.data_dir / "quant.db")
        app.state.quant_snapshots = quant_snapshots
        app.state.quant_repo = quant_repo
        brain_store = BrainStore(config.data_dir / "brain.db")
        brain_scheduler = BrainScheduler(
            brain_store,
            store,
            engine,
            config,
            llm_client_factory=llm_client_factory,
        )
        app.state.brain_store = brain_store
        app.state.brain_scheduler = brain_scheduler
        app.state.maintenance = {}
        if worker:
            tracking_task = asyncio.create_task(maintenance(app))
            engine.start()
            brain_scheduler.start()
        try:
            yield
        finally:
            if worker:
                tracking_task.cancel()
                with suppress(asyncio.CancelledError):
                    await tracking_task
            await brain_scheduler.stop()
            await engine.stop()
            if owned_client:
                await client.aclose()
            if em_proxy_client is not None:
                await em_proxy_client.aclose()
                configure_cn_provider(source="auto", proxy_url="")
            brain_store.close()
            quant_repo.close()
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
        now_dt = datetime.now(app.state.engine.tz)
        for it in items:
            try:
                snap = json.loads(it.get("last_indicators") or "{}")
            except ValueError:
                snap = {}
            rec = score_item(it.get("last_percentile"), snap, it.get("last_change_pct"))
            it["recommendation"] = rec
            it["action_advice"] = advise_watchlist_action(
                it.get("last_percentile"), snap, it.get("last_change_pct"), rec
            )
            it["intraday_t"] = evaluate_intraday_t(
                market=it.get("market") or "cn",
                last_price=it.get("last_price"),
                change_pct=it.get("last_change_pct"),
                snap=snap,
                has_position=False,
                now_dt=now_dt,
            )
        return items

    def _enrich_holdings(holdings: list[dict]) -> list[dict]:
        now_dt = datetime.now(app.state.engine.tz)
        ai_maps: dict[int, dict] = {}
        diag_maps: dict[int, dict] = {}
        brain_store: BrainStore | None = getattr(app.state, "brain_store", None)
        for h in holdings:
            try:
                snap = json.loads(h.get("last_indicators") or "{}")
            except ValueError:
                snap = {}
            h["action_advice"] = advise_holding_action(h, h.get("last_percentile"), snap)
            h["loss_diagnosis"] = diagnose_losing_holding(h, h.get("last_percentile"), snap)
            h["recovery_progress"] = evaluate_recovery_plan(h)
            h["intraday_t"] = evaluate_intraday_t(
                market=h.get("market") or "cn",
                last_price=h.get("last_price"),
                change_pct=h.get("last_change_pct"),
                snap=snap,
                has_position=True,
                shares=float(h.get("shares") or 0),
                now_dt=now_dt,
                open_t_trades=h.get("open_t_trades"),
                recent_t_trades=h.get("recent_t_trades"),
                t_summary=h.get("t_summary"),
                recent_txns=h.get("recent_txns"),
            )
            h["open_t_status"] = evaluate_open_t_trades(h, now_dt=now_dt)
            if brain_store is not None:
                uid = int(h.get("user_id") or 1)
                if uid not in ai_maps:
                    ai_maps[uid] = brain_store.get_latest_actions_map(uid)
                if uid not in diag_maps:
                    diag_maps[uid] = brain_store.get_holding_diagnoses_map(uid)
                h["ai_decision"] = ai_maps[uid].get((str(h["symbol"]).upper(), str(h["market"]).lower()))
                h["ai_holding_diagnosis"] = diag_maps[uid].get(int(h["id"]))
            else:
                h["ai_decision"] = None
                h["ai_holding_diagnosis"] = None
            bars_sp = app.state.store.load_bars(h["symbol"], h["market"], limit=24)
            pts = [round(float(b.close), 4) for b in bars_sp if b.close and b.close > 0]
            if h.get("last_price") and float(h["last_price"]) > 0:
                lp = round(float(h["last_price"]), 4)
                if not pts or abs(pts[-1] - lp) > 1e-6:
                    pts.append(lp)
            h["sparkline"] = pts[-24:]
        return holdings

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

    def _holdings_summary(holdings: list[dict]) -> dict:
        active = [h for h in holdings if float(h.get("shares") or 0) > 0]
        total_cost = round(sum(float(h.get("cost_amount") or 0) for h in active), 2)
        valued = [h for h in active if h.get("market_value") is not None]
        if valued:
            total_val = round(sum(float(h["market_value"]) for h in valued), 2)
            valued_cost = round(sum(float(h.get("cost_amount") or 0) for h in valued), 2)
            total_pnl = round(total_val - valued_cost, 2)
            total_pnl_pct = round((total_pnl / valued_cost) * 100.0, 2) if valued_cost > 0 else 0.0
        else:
            total_val = None
            total_pnl = None
            total_pnl_pct = None
        return {
            "count": len(holdings),
            "active_count": len(active),
            "total_cost": total_cost,
            "total_value": total_val,
            "total_pnl": total_pnl,
            "total_pnl_pct": total_pnl_pct,
        }

    @app.get("/api/state")
    async def get_state(request: Request):
        user = require_auth(request)
        uid = user["id"]
        store: Store = app.state.store
        engine: RadarEngine = app.state.engine
        settings = store.get_settings(config.default_bark_url, user_id=uid)
        holdings = _enrich_holdings(store.list_holdings(user_id=uid))
        brain_store: BrainStore | None = getattr(app.state, "brain_store", None)
        portfolio_ai = brain_store.get_portfolio_diagnosis(uid, scope="all") if brain_store is not None else None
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
            "holdings": holdings,
            "holdings_summary": _holdings_summary(holdings),
            "portfolio_ai_diagnosis": portfolio_ai,
            "rules": _rules_public(store.list_rules(user_id=uid)),
            "history": store.list_history(80, user_id=uid),
        }

    # --- Holdings (My Purchased Positions) ---

    @app.get("/api/holdings")
    async def list_holdings(request: Request):
        user = require_auth(request)
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        return {"holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.post("/api/holdings")
    async def create_holding(request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            holding = app.state.store.create_holding(body, user_id=user["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        # Fetch fresh quote immediately if price missing
        if holding.get("last_price") is None:
            try:
                await app.state.engine.refresh_holdings(user_id=user["id"], force=True)
                holding = app.state.store.get_holding(holding["id"], user_id=user["id"]) or holding
            except Exception:
                pass
        holdings = app.state.store.list_holdings(user_id=user["id"])
        return {"ok": True, "holding": holding, "summary": _holdings_summary(holdings)}

    @app.put("/api/holdings/{holding_id}")
    async def update_holding(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            holding = app.state.store.update_holding(holding_id, body, user_id=user["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not holding:
            raise HTTPException(404, "持仓记录不存在")
        holdings = app.state.store.list_holdings(user_id=user["id"])
        return {"ok": True, "holding": holding, "summary": _holdings_summary(holdings)}

    @app.post("/api/holdings/{holding_id}/trade")
    async def trade_holding(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            holding = app.state.store.trade_holding(
                holding_id,
                side=str(body.get("side") or "buy"),
                shares=float(body.get("shares") or 0),
                price=float(body.get("price") or 0),
                txn_date=str(body.get("txn_date") or ""),
                note=str(body.get("note") or ""),
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = app.state.store.list_holdings(user_id=user["id"])
        return {"ok": True, "holding": holding, "summary": _holdings_summary(holdings)}

    @app.get("/api/holdings/{holding_id}/txns")
    async def list_holding_txns(holding_id: int, request: Request):
        user = require_auth(request)
        txns = app.state.store.list_holding_txns(holding_id, user_id=user["id"])
        return {"txns": txns}

    @app.delete("/api/holdings/{holding_id}/txns/{txn_id}")
    async def delete_holding_txn(holding_id: int, txn_id: int, request: Request):
        user = require_auth(request)
        updated = app.state.store.delete_holding_txn(holding_id, txn_id, user_id=user["id"])
        if not updated:
            raise HTTPException(404, "交易记录不存在")
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), updated)
        return {"ok": True, "holding": enriched_one, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.delete("/api/holdings/{holding_id}")
    async def delete_holding(holding_id: int, request: Request):
        user = require_auth(request)
        ok = app.state.store.delete_holding(holding_id, user_id=user["id"])
        if not ok:
            raise HTTPException(404, "持仓记录不存在")
        holdings = app.state.store.list_holdings(user_id=user["id"])
        return {"ok": True, "summary": _holdings_summary(holdings)}

    @app.post("/api/holdings/refresh")
    async def refresh_holdings_now(request: Request):
        user = require_auth(request)
        res = await app.state.engine.refresh_holdings(user_id=user["id"], force=True)
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        return {"ok": True, "result": res, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.post("/api/holdings/{holding_id}/simulate-add")
    async def simulate_holding_add(holding_id: int, request: Request):
        user = require_auth(request)
        h = app.state.store.get_holding(holding_id, user_id=user["id"])
        if not h:
            raise HTTPException(404, "持仓记录不存在")
        body = await request.json()
        cur_px = h.get("last_price") or h.get("avg_cost")
        try:
            sim = simulate_averaging_down(
                shares=h["shares"],
                avg_cost=h["avg_cost"],
                current_price=float(cur_px),
                market=h["market"],
                add_amount=body.get("add_amount"),
                add_price=body.get("add_price"),
                target_loss_pct=body.get("target_loss_pct"),
                fee_rate_pct=body.get("fee_rate_pct"),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True, "simulation": sim}

    @app.post("/api/holdings/{holding_id}/recovery-plan")
    async def adopt_recovery_plan(holding_id: int, request: Request):
        user = require_auth(request)
        h = app.state.store.get_holding(holding_id, user_id=user["id"])
        if not h:
            raise HTTPException(404, "持仓记录不存在")
        body = await request.json()
        plan_key = str(body.get("plan_key") or "").strip()
        if not plan_key:
            raise HTTPException(400, "缺少 plan_key")
        try:
            snap = json.loads(h.get("last_indicators") or "{}")
        except ValueError:
            snap = {}
        try:
            plan = build_recovery_plan_state(h, plan_key, percentile=h.get("last_percentile"), snap=snap)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        updated = app.state.store.set_holding_recovery_plan(holding_id, plan, user_id=user["id"])
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), updated)
        return {"ok": True, "holding": enriched_one, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.post("/api/holdings/{holding_id}/recovery-plan/step")
    async def toggle_holding_recovery_step(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        step_id = str(body.get("step_id") or "").strip()
        done = bool(body.get("done", True))
        if not step_id:
            raise HTTPException(400, "缺少 step_id")
        try:
            updated = app.state.store.toggle_recovery_step(holding_id, step_id, done, user_id=user["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not updated:
            raise HTTPException(404, "持仓记录不存在")
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), updated)
        return {"ok": True, "holding": enriched_one, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.delete("/api/holdings/{holding_id}/recovery-plan")
    async def clear_holding_recovery_plan(holding_id: int, request: Request):
        user = require_auth(request)
        updated = app.state.store.set_holding_recovery_plan(holding_id, None, user_id=user["id"])
        if not updated:
            raise HTTPException(404, "持仓记录不存在")
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        return {"ok": True, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.get("/api/holdings/{holding_id}/t-trades")
    async def list_holding_t_trades(holding_id: int, request: Request):
        user = require_auth(request)
        h = app.state.store.get_holding(holding_id, user_id=user["id"])
        if not h:
            raise HTTPException(404, "持仓记录不存在")
        return {"ok": True, "t_trades": app.state.store.list_t_trades(holding_id, user_id=user["id"])}

    @app.post("/api/holdings/{holding_id}/t-trade")
    async def create_holding_t_trade(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            res = app.state.store.record_t_trade(
                holding_id,
                direction=str(body.get("direction") or "positive"),
                shares=float(body.get("shares") or 0),
                buy_price=float(body.get("buy_price") or 0),
                sell_price=float(body.get("sell_price") or 0),
                fee=float(body.get("fee") or 0),
                trade_date=str(body.get("trade_date") or ""),
                note=str(body.get("note") or ""),
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), res["holding"])
        return {
            "ok": True,
            "t_trade": res["t_trade"],
            "holding": enriched_one,
            "holdings": holdings,
            "summary": _holdings_summary(holdings),
        }

    @app.post("/api/holdings/{holding_id}/t-trade/open")
    async def open_holding_t_trade(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            res = app.state.store.open_t_trade(
                holding_id,
                direction=str(body.get("direction") or "reverse"),
                shares=float(body.get("shares") or 0),
                entry_price=float(body.get("entry_price") or 0),
                target_price=float(body.get("target_price") or 0),
                trade_date=str(body.get("trade_date") or ""),
                note=str(body.get("note") or ""),
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), res["holding"])
        return {
            "ok": True,
            "t_trade": res["t_trade"],
            "holding": enriched_one,
            "holdings": holdings,
            "summary": _holdings_summary(holdings),
        }

    @app.post("/api/holdings/{holding_id}/t-trades/{t_id}/close")
    async def close_holding_t_trade(holding_id: int, t_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            res = app.state.store.close_t_trade(
                holding_id,
                t_id,
                close_price=float(body.get("close_price") or 0),
                fee=float(body.get("fee") or 0),
                note=body.get("note"),
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), res["holding"])
        return {
            "ok": True,
            "t_trade": res["t_trade"],
            "holding": enriched_one,
            "holdings": holdings,
            "summary": _holdings_summary(holdings),
        }

    @app.post("/api/holdings/{holding_id}/t-trades/{t_id}/to-txn")
    async def convert_open_t_trade_to_txn(holding_id: int, t_id: int, request: Request):
        user = require_auth(request)
        try:
            res = app.state.store.convert_open_t_to_txn(holding_id, t_id, user_id=user["id"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), res["holding"])
        return {
            "ok": True,
            "side": res["side"],
            "shares": res["shares"],
            "price": res["price"],
            "holding": enriched_one,
            "holdings": holdings,
            "summary": _holdings_summary(holdings),
        }

    @app.delete("/api/holdings/{holding_id}/t-trades/{t_id}")
    async def delete_holding_t_trade(holding_id: int, t_id: int, request: Request):
        user = require_auth(request)
        updated = app.state.store.delete_t_trade(holding_id, t_id, user_id=user["id"])
        if not updated:
            raise HTTPException(404, "做 T 记录不存在")
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        enriched_one = next((x for x in holdings if x["id"] == holding_id), updated)
        return {"ok": True, "holding": enriched_one, "holdings": holdings, "summary": _holdings_summary(holdings)}

    @app.get("/api/live-quote")
    async def get_live_quote(symbol: str, market: str = "cn", request: Request = None):
        require_auth(request)
        sym = str(symbol or "").strip().upper()
        mkt = str(market or "cn").strip().lower()
        if not sym:
            raise HTTPException(400, "请输入标的代码")
        if mkt not in MARKETS:
            raise HTTPException(400, f"不支持的市场类型: {mkt}")
        try:
            quote = await app.state.engine.fetcher(app.state.engine.client, sym, mkt)
        except Exception as exc:
            raise HTTPException(400, f"获取实时行情失败：{exc}") from None

        bars = app.state.store.load_bars(sym, mkt, limit=60)
        snap = enrich_intraday_snapshot({}, quote, bars)
        now_dt = datetime.now(app.state.engine.tz)
        it_res = evaluate_intraday_t(
            market=mkt,
            last_price=quote.price,
            change_pct=quote.change_pct,
            snap=snap,
            has_position=False,
            now_dt=now_dt,
        )
        amp_pct = None
        if quote.day_high and quote.day_low and quote.prev_close and quote.prev_close > 0:
            amp_pct = round((quote.day_high - quote.day_low) / quote.prev_close * 100.0, 2)
        return {
            "ok": True,
            "fetched_at": time.time(),
            "quote": {
                "symbol": quote.symbol,
                "market": quote.market,
                "name": quote.name,
                "price": quote.price,
                "change_pct": quote.change_pct,
                "currency": quote.currency,
                "date": quote.date,
                "day_open": quote.day_open,
                "day_high": quote.day_high,
                "day_low": quote.day_low,
                "prev_close": quote.prev_close,
                "vwap": quote.vwap,
                "amplitude_pct": amp_pct,
                "pe": quote.pe,
                "pb": quote.pb,
            },
            "intraday_t": it_res,
        }

    @app.get("/api/intraday-chart")
    async def get_intraday_chart(symbol: str, market: str = "cn", request: Request = None):
        require_auth(request)
        sym = str(symbol or "").strip().upper()
        mkt = str(market or "cn").strip().lower()
        if not sym:
            raise HTTPException(400, "请输入标的代码")
        if mkt not in MARKETS:
            raise HTTPException(400, f"不支持的市场类型: {mkt}")

        series = {"mode": "intraday", "date": None, "prev_close": None, "points": []}
        if mkt in ("cn", "hk", "us"):
            try:
                series = await fetch_intraday_series(app.state.engine.client, sym, mkt)
            except Exception:
                series = {"mode": "intraday", "date": None, "prev_close": None, "points": []}

        # Fallback to recent 30 daily bars (always used for off-exchange funds, or when minute line unavailable)
        if not series.get("points"):
            bars = app.state.store.load_bars(sym, mkt, limit=30)
            if not bars:
                try:
                    bars = await fetch_bars(app.state.engine.client, sym, mkt, days=45)
                except Exception:
                    bars = []
            pts = [{"t": b.date[5:], "p": round(float(b.close), 4), "v": None} for b in bars[-30:] if b.close > 0]
            prev_c = round(float(bars[-2].close), 4) if len(bars) >= 2 else (round(float(bars[0].close), 4) if bars else None)
            series = {
                "mode": "daily",
                "date": bars[-1].date if bars else None,
                "prev_close": prev_c,
                "points": pts,
            }

        return {"ok": True, "symbol": sym, "market": mkt, **series}

    @app.post("/api/holdings/{holding_id}/convert")
    async def convert_fund_holding(holding_id: int, request: Request):
        user = require_auth(request)
        body = await request.json()
        try:
            conv = app.state.store.convert_fund_holding(
                holding_id,
                to_symbol=str(body.get("to_symbol") or ""),
                to_name=str(body.get("to_name") or ""),
                convert_shares=float(body.get("convert_shares") or 0),
                from_nav=float(body.get("from_nav") or 0),
                to_nav=float(body.get("to_nav") or 0),
                to_shares=float(body["to_shares"]) if body.get("to_shares") not in (None, "") else None,
                fee=float(body.get("fee") or 0),
                txn_date=str(body.get("txn_date") or ""),
                note=str(body.get("note") or ""),
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        holdings = _enrich_holdings(app.state.store.list_holdings(user_id=user["id"]))
        return {"ok": True, "conversion": conv, "holdings": holdings, "summary": _holdings_summary(holdings)}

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
            slip = max(0.0, min(500.0, float(body.get("slippage_bps", 0))))
            fee = max(0.0, min(1.0, float(body.get("fee_pct", 0.05))))
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"参数无效：{exc}") from None
        bars = await app.state.engine.history.get_bars(item["symbol"], item["market"])
        if not bars:
            raise HTTPException(400, "暂时无法获取该标的的历史日线，请稍后再试")
        try:
            return run_backtest(template, bars, params, fee_pct=fee, slippage_bps=slip)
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

    @app.get("/api/fund-rotation")
    async def get_fund_rotation(request: Request):
        user = require_auth(request)
        return app.state.engine.get_cached_fund_rotation(user_id=user["id"])

    @app.post("/api/fund-rotation/scan")
    async def scan_fund_rotation(request: Request):
        user = require_auth(request)
        return await app.state.engine.scan_fund_rotation(force=True, user_id=user["id"])

    @app.post("/api/fund-rotation/push")
    async def push_fund_rotation(request: Request):
        user = require_auth(request)
        try:
            entry = await app.state.engine.push_fund_rotation(user_id=user["id"])
            return {"ok": True, "entry": entry}
        except Exception as exc:
            raise HTTPException(400, f"推送基金轮动失败：{exc}") from None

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

    app.include_router(tracking_router(require_auth))
    app.include_router(build_quant_router(require_auth))
    app.include_router(build_brain_router(require_auth))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _asset_hash(filename: str) -> str:
        p = STATIC_DIR / filename
        return hashlib.sha256(p.read_bytes()).hexdigest()[:10] if p.exists() else "0"

    _css_v = _asset_hash("app.css")
    _js_v = _asset_hash("app.js")
    _index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    _index_html = re.sub(r'(/static/app\.css)(?:\?v=[^"]*)?', rf"\1?v={_css_v}", _index_html)
    _index_html = re.sub(r'(/static/app\.js)(?:\?v=[^"]*)?', rf"\1?v={_js_v}", _index_html)

    _index_html = _index_html.replace("tracking.js?v=1", "tracking.js?v=" + _asset_hash("tracking.js"))

    @app.get("/")
    async def index():
        return HTMLResponse(
            content=_index_html,
            headers={"Cache-Control": "no-store"},
        )

    return app
