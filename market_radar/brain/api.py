"""FastAPI router for the AI Decision Brain (/api/brain/*)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from .committee import review_holding_recovery_plan
from .llm import LLM_PRESETS, LLMClient, LLMConfig
from .scheduler import BrainScheduler
from .store import BrainStore


def _collect_cached_prices(radar_store, user_id: int) -> dict[tuple[str, str], float]:
    price_map: dict[tuple[str, str], float] = {}
    for h in radar_store.list_holdings(user_id=user_id):
        if h.get("last_price"):
            price_map[(str(h["symbol"]), str(h["market"]))] = float(h["last_price"])
    for it in radar_store.list_items(user_id=user_id):
        if it.get("last_price"):
            price_map[(str(it["symbol"]), str(it["market"]))] = float(it["last_price"])
    return price_map


def build_brain_router(require_auth: Callable[[Request], dict]) -> APIRouter:
    router = APIRouter(prefix="/api/brain", tags=["brain"])

    def _deps(request: Request) -> tuple[BrainStore, BrainScheduler]:
        return request.app.state.brain_store, request.app.state.brain_scheduler

    @router.get("/overview")
    async def brain_overview(request: Request, limit: int = 15):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, _ = _deps(request)
        cfg = request.app.state.config

        # Keep tracked signal prices synced with latest cached radar quotes
        price_map = _collect_cached_prices(request.app.state.store, uid)
        if price_map:
            brain_store.refresh_signal_prices(uid, price_map)

        return {
            "presets": LLM_PRESETS,
            "config": brain_store.get_public_config(
                uid,
                env_base_url=cfg.llm_base_url,
                env_api_key=cfg.llm_api_key,
                env_model=cfg.llm_model,
            ),
            "performance": brain_store.get_performance_summary(uid),
            "runs": brain_store.list_runs(uid, limit=limit),
            "signals": brain_store.list_signals(uid, limit=40),
        }

    @router.post("/config")
    async def save_brain_config(request: Request):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, _ = _deps(request)
        cfg = request.app.state.config
        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            raise HTTPException(400, "无效的 JSON 请求体") from None
        try:
            saved = brain_store.save_config(
                body,
                user_id=uid,
                env_base_url=cfg.llm_base_url,
                env_api_key=cfg.llm_api_key,
                env_model=cfg.llm_model,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"配置无效：{exc}") from None
        return {"ok": True, "config": saved}

    @router.post("/test-llm")
    async def test_llm_connection(request: Request):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, scheduler = _deps(request)
        cfg = request.app.state.config
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                body = await request.json()
        except Exception:
            pass

        saved_cfg = brain_store.get_config(
            uid,
            env_base_url=cfg.llm_base_url,
            env_api_key=cfg.llm_api_key,
            env_model=cfg.llm_model,
        )
        llm_cfg = LLMConfig(
            base_url=str(body.get("llm_base_url") or saved_cfg["llm_base_url"]).strip(),
            api_key=str(body.get("llm_api_key") or saved_cfg["llm_api_key"]).strip(),
            model=str(body.get("llm_model") or saved_cfg["llm_model"]).strip(),
            temperature=0.0,
            timeout_seconds=min(30.0, float(saved_cfg.get("llm_timeout_seconds", 60))),
        )
        if not llm_cfg.is_configured:
            raise HTTPException(400, "请先填写 Base URL 和模型名称")
        client: LLMClient = scheduler.llm_client_factory(llm_cfg)
        try:
            res = await client.test_connection()
            return res
        except Exception as exc:
            raise HTTPException(400, f"大模型连通性测试失败：{exc}") from None

    @router.post("/run")
    async def run_brain_now(request: Request):
        user = require_auth(request)
        uid = int(user["id"])
        _, scheduler = _deps(request)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                body = await request.json()
        except Exception:
            pass
        refresh_quotes = bool(body.get("refresh_quotes", True))
        push_bark = body.get("push_bark")
        if push_bark is not None:
            push_bark = bool(push_bark)
        try:
            run = await scheduler.run_for_user(
                uid,
                trigger="manual",
                refresh_quotes=refresh_quotes,
                enforce_open_market=False,
                push_bark=push_bark,
            )
            return {"ok": True, "run": run}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:
            raise HTTPException(500, f"AI 投委会研判失败：{exc}") from None

    @router.post("/refresh-outcomes")
    async def refresh_signal_outcomes(request: Request):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, _ = _deps(request)
        engine = request.app.state.engine

        signals = brain_store.list_signals(uid, limit=100)
        keys = sorted({(str(s["symbol"]), str(s["market"])) for s in signals if s.get("symbol")})
        price_map = _collect_cached_prices(request.app.state.store, uid)

        async def _fetch_one(sym: str, mkt: str) -> None:
            try:
                q = await engine.fetcher(engine.client, sym, mkt)
                if q and q.price and q.price > 0:
                    price_map[(sym, mkt)] = float(q.price)
            except Exception:
                pass

        if keys:
            await asyncio.gather(*(_fetch_one(s, m) for s, m in keys[:25]))
        updated = brain_store.refresh_signal_prices(uid, price_map)
        return {
            "ok": True,
            "updated": updated,
            "performance": brain_store.get_performance_summary(uid),
            "signals": brain_store.list_signals(uid, limit=40),
        }

    @router.get("/runs/{run_id}")
    async def get_brain_run(request: Request, run_id: int):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, _ = _deps(request)
        run = brain_store.get_run(run_id, user_id=uid)
        if not run:
            raise HTTPException(404, "决策记录不存在")
        return {"run": run}

    @router.post("/holdings/{holding_id}/review-recovery")
    async def review_recovery_with_ai(request: Request, holding_id: int):
        user = require_auth(request)
        uid = int(user["id"])
        brain_store, scheduler = _deps(request)
        cfg = request.app.state.config
        brain_cfg = brain_store.get_config(
            uid,
            env_base_url=cfg.llm_base_url,
            env_api_key=cfg.llm_api_key,
            env_model=cfg.llm_model,
        )
        llm_cfg = brain_store.to_llm_config(brain_cfg)
        if not llm_cfg.is_configured:
            raise HTTPException(400, "尚未配置大模型，请先在左侧「AI 决策大脑」中填写 API Key 并保存")
        client = scheduler.llm_client_factory(llm_cfg)
        try:
            return await review_holding_recovery_plan(
                llm_client=client,
                radar_store=request.app.state.store,
                radar_engine=request.app.state.engine,
                user_id=uid,
                holding_id=holding_id,
                brain_cfg=brain_cfg,
                refresh_quote=True,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:
            raise HTTPException(500, f"AI 复核回本策略失败：{exc}") from None

    return router
