"""Intraday periodic scheduler for the AI Decision Brain."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Any, Callable

from ..engine import is_market_open
from .committee import build_decision_context, evaluate_change_gate, run_committee_decision
from .llm import LLMClient, LLMConfig
from .store import BrainStore


class BrainScheduler:
    """Background loop that triggers AI committee runs periodically during open market hours."""

    def __init__(
        self,
        brain_store: BrainStore,
        radar_store,
        radar_engine,
        config,
        *,
        llm_client_factory: Callable[[LLMConfig], LLMClient] | None = None,
        tick_seconds: int = 60,
    ):
        self.brain_store = brain_store
        self.radar_store = radar_store
        self.radar_engine = radar_engine
        self.config = config
        self.llm_client_factory = llm_client_factory or (lambda llm_cfg: LLMClient(llm_cfg))
        self.tick_seconds = max(10, int(tick_seconds))
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._user_locks: dict[int, asyncio.Lock] = {}

    def _lock_for(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="brain-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_seconds)
            except asyncio.TimeoutError:
                continue

    def _user_has_open_market(self, user_id: int, brain_cfg: dict[str, Any], now_dt: datetime) -> bool:
        settings = self.radar_store.get_settings(self.config.default_bark_url, user_id=user_id)
        respect_holidays = bool(settings.get("respect_holidays", True))
        custom_holidays = settings.get("custom_holidays") or {}
        synced_holidays = self.radar_store.get_synced_holidays()

        markets: set[str] = set()
        if brain_cfg.get("include_holdings", True):
            for h in self.radar_store.list_holdings(user_id=user_id):
                if float(h.get("shares") or 0.0) > 0:
                    markets.add(str(h["market"]))
        if brain_cfg.get("include_watchlist", True):
            for it in self.radar_store.list_items(user_id=user_id):
                if it.get("enabled", 1):
                    markets.add(str(it["market"]))

        return any(
            is_market_open(
                mkt,
                now_dt,
                custom_holidays=custom_holidays,
                respect_holidays=respect_holidays,
                synced_holidays=synced_holidays,
            )
            for mkt in markets
        )

    async def run_for_user(
        self,
        user_id: int,
        *,
        trigger: str = "manual",
        refresh_quotes: bool = True,
        enforce_open_market: bool = False,
        push_bark: bool | None = None,
        precomputed_context: tuple[dict[str, Any], dict[tuple[str, str], float]] | None = None,
    ) -> dict[str, Any]:
        async with self._lock_for(user_id):
            brain_cfg = self.brain_store.get_config(
                user_id,
                env_base_url=self.config.llm_base_url,
                env_api_key=self.config.llm_api_key,
                env_model=self.config.llm_model,
            )
            llm_cfg = self.brain_store.to_llm_config(brain_cfg)
            if not llm_cfg.is_configured:
                raise ValueError("尚未配置大模型，请先填写 Base URL、API Key 和模型名称")
            client = self.llm_client_factory(llm_cfg)
            try:
                return await run_committee_decision(
                    llm_client=client,
                    brain_store=self.brain_store,
                    radar_store=self.radar_store,
                    radar_engine=self.radar_engine,
                    user_id=user_id,
                    brain_cfg=brain_cfg,
                    trigger=trigger,
                    refresh_quotes=refresh_quotes,
                    enforce_open_market=enforce_open_market,
                    push_bark=push_bark,
                    precomputed_context=precomputed_context,
                )
            except Exception as exc:
                if trigger == "scheduled":
                    self.brain_store.save_run(
                        user_id=user_id,
                        trigger=trigger,
                        status="failed",
                        model=llm_cfg.model,
                        market_view="",
                        risk_level="medium",
                        suggested_max_position_pct=None,
                        context={},
                        technical={},
                        valuation={},
                        risk={},
                        chair={},
                        final_actions=[],
                        guardrail_notes=[],
                        error=str(exc),
                    )
                raise

    async def tick_once(self, *, now_ts: float | None = None, now_dt: datetime | None = None) -> list[int]:
        """Check all auto-enabled users and trigger due committee runs during open hours."""
        ts = now_ts if now_ts is not None else time.time()
        dt = now_dt or datetime.now(timezone(timedelta(hours=self.config.timezone_offset_hours)))
        triggered_users: list[int] = []

        for uid in self.brain_store.list_auto_enabled_user_ids():
            brain_cfg = self.brain_store.get_config(
                uid,
                env_base_url=self.config.llm_base_url,
                env_api_key=self.config.llm_api_key,
                env_model=self.config.llm_model,
            )
            llm_cfg = self.brain_store.to_llm_config(brain_cfg)
            if not llm_cfg.is_configured:
                continue
            interval_sec = max(600, int(brain_cfg.get("interval_minutes", 60)) * 60)
            last_at = float(brain_cfg.get("last_auto_run_at") or 0.0)
            if ts - last_at < interval_sec:
                continue
            if not self._user_has_open_market(uid, brain_cfg, dt):
                continue

            self.brain_store.mark_auto_run(uid, ts)
            try:
                context, price_map = await build_decision_context(
                    radar_store=self.radar_store,
                    radar_engine=self.radar_engine,
                    user_id=uid,
                    brain_cfg=brain_cfg,
                    refresh_quotes=True,
                )
                if price_map:
                    self.brain_store.refresh_signal_prices(uid, price_map)
                if not context.get("assets"):
                    continue

                last_run = self.brain_store.get_latest_succeeded_run(uid)
                should_run, gate_reason = evaluate_change_gate(
                    context,
                    last_run,
                    min_price_change_pct=float(brain_cfg.get("min_price_change_pct", 1.5)),
                    heartbeat_minutes=int(brain_cfg.get("heartbeat_minutes", 240)),
                    now_ts=ts,
                )
                if not should_run:
                    self.brain_store.record_skip(uid, gate_reason, ts)
                    continue

                await self.run_for_user(
                    uid,
                    trigger="scheduled",
                    refresh_quotes=False,
                    enforce_open_market=True,
                    precomputed_context=(context, price_map),
                )
                triggered_users.append(uid)
            except Exception:
                continue

        return triggered_users
