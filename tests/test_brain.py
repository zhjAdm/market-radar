"""Tests for AI Decision Brain (LLM client, multi-role committee, hard guardrails, scheduler, API)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from market_radar.app import create_app
from market_radar.brain.committee import apply_hard_guardrails, evaluate_change_gate
from market_radar.brain.llm import LLMClient, LLMConfig, LLMResult, extract_json_object, mask_api_key
from market_radar.brain.store import BrainStore, evaluate_signal_outcome
from market_radar.config import Config
from market_radar.providers import Bar, Quote


class FakeLLMClient(LLMClient):
    """Deterministic stub LLM returning structured committee opinions."""

    def __init__(self, config: LLMConfig, *, chair_actions: list[dict[str, Any]] | None = None):
        super().__init__(config)
        self.calls: list[str] = []
        self._chair_actions = chair_actions

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResult:
        self.calls.append(system_prompt[:24])
        if "连通性测试" in system_prompt:
            data = {"ok": True, "reply": "connected"}
        elif "亏损持仓解套顾问" in system_prompt:
            data = {
                "verdict": "switch",
                "verdict_label": "建议切换方案",
                "recommended_plan_key": "grid_t",
                "recommended_plan_title": "底仓做T降本",
                "confidence": 0.81,
                "summary": "该持仓深套且占总仓位过高，不宜继续大举补仓，建议利用底仓日内做T逐步降本并逢反弹减仓。",
                "action_steps": ["依托分时均价下方低吸、冲高反T卖出", "单票占比降至30%前暂停新增资金补仓"],
                "risk_warning": "切忌单边下跌时盲目重仓抄底",
            }
        elif "【技术面分析师】" in system_prompt:
            data = {
                "summary": "沪深300ETF超卖企稳，QQQ短线偏强",
                "market_bias": "bullish",
                "picks": [
                    {"symbol": "510300", "market": "cn", "stance": "bullish", "score": 78, "key_signals": ["RSI超卖"], "comment": "具备反弹动能"},
                    {"symbol": "QQQ", "market": "us", "stance": "neutral", "score": 60, "key_signals": ["高位震荡"], "comment": "留意追高风险"},
                ],
            }
        elif "【估值与基本面分析师】" in system_prompt:
            data = {
                "summary": "A股宽基处于低位，美股估值偏高",
                "allocation_view": "逢低配置低估宽基，高位资产适度止盈",
                "picks": [
                    {"symbol": "510300", "market": "cn", "stance": "undervalued", "score": 82, "comment": "5年低分位"},
                    {"symbol": "QQQ", "market": "us", "stance": "overvalued", "score": 40, "comment": "分位偏高"},
                ],
            }
        elif "【首席风控官" in system_prompt:
            data = {
                "summary": "整体风险可控，注意单标的仓位上限",
                "risk_level": "medium",
                "suggested_max_position_pct": 85,
                "warnings": ["美股高位波动加大"],
                "veto_symbols": [],
            }
        else:
            actions = self._chair_actions if self._chair_actions is not None else [
                {
                    "symbol": "510300",
                    "market": "cn",
                    "name": "沪深300ETF",
                    "action": "buy",
                    "confidence": 0.82,
                    "suggested_pct": 25.0,  # exceeds default 15% cap -> should be adjusted
                    "target_weight_pct": 25.0,
                    "stop_loss_ref": "3.60",
                    "take_profit_ref": "4.20",
                    "reason": "估值低位叠加技术面企稳，建议分批建仓",
                },
                {
                    "symbol": "QQQ",
                    "market": "us",
                    "name": "纳斯达克100",
                    "action": "reduce",
                    "confidence": 0.75,
                    "suggested_pct": 10.0,
                    "target_weight_pct": 20.0,
                    "stop_loss_ref": "",
                    "take_profit_ref": "520",
                    "reason": "高位获利盘较重，适度减仓锁盈",
                },
            ]
            data = {
                "market_view": "低估宽基逢低布局，高位成长适度减仓",
                "risk_level": "medium",
                "suggested_max_position_pct": 95,  # exceeds 100 - min_cash(10) = 90 -> capped
                "actions": actions,
            }
        return LLMResult(
            data=data,
            raw_text=json.dumps(data, ensure_ascii=False),
            model=self.config.model or "fake-model",
            prompt_tokens=120,
            completion_tokens=80,
            total_tokens=200,
            latency_ms=15,
        )


def test_llm_json_extraction_and_endpoint():
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('好的，结果如下：\n```json\n{"ok": true, "v": 2}\n```') == {"ok": True, "v": 2}
    assert extract_json_object('前缀说明 {"nested": {"x": 3}} 尾注') == {"nested": {"x": 3}}
    with pytest.raises(ValueError):
        extract_json_object("没有 JSON 的纯文本")

    assert LLMConfig(base_url="https://api.deepseek.com", model="deepseek-chat").chat_endpoint() == "https://api.deepseek.com/v1/chat/completions"
    assert LLMConfig(base_url="https://api.deepseek.com/v1", model="deepseek-chat").chat_endpoint() == "https://api.deepseek.com/v1/chat/completions"
    assert LLMConfig(base_url="https://generativelanguage.googleapis.com/v1beta/openai", model="gemini-2.5-flash").chat_endpoint() == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert mask_api_key("sk-1234567890abcd") == "sk-1...abcd"


def test_signal_outcome_evaluation():
    ret, hit = evaluate_signal_outcome("buy", 10.0, 10.5)
    assert ret == 5.0 and hit == 1
    ret, hit = evaluate_signal_outcome("buy", 10.0, 9.5)
    assert ret == -5.0 and hit == 0
    ret, hit = evaluate_signal_outcome("sell", 10.0, 9.2)
    assert ret == -8.0 and hit == 1
    ret, hit = evaluate_signal_outcome("reduce", 10.0, 10.8)
    assert ret == 8.0 and hit == 0


def test_hard_guardrails(tmp_path: Path):
    bstore = BrainStore(tmp_path / "brain.db")
    context = {
        "assets": [
            {
                "symbol": "510300",
                "market": "cn",
                "name": "沪深300ETF",
                "price": 3.85,
                "is_holding": False,
                "holding": None,
                "market_open": True,
            },
            {
                "symbol": "512480",
                "market": "cn",
                "name": "半导体ETF",
                "price": 1.10,
                "is_holding": True,
                "holding": {"weight_pct": 35.0},
                "market_open": True,
            },
            {
                "symbol": "QQQ",
                "market": "us",
                "name": "纳指100",
                "price": 500.0,
                "is_holding": False,
                "holding": None,
                "market_open": False,
                "market_status_reason": "非交易时段",
            },
        ]
    }
    cfg = {
        "min_confidence": 0.65,
        "max_single_weight_pct": 30.0,
        "max_single_action_pct": 15.0,
        "min_cash_pct": 10.0,
        "cooldown_minutes": 120,
    }
    chair_data = {
        "suggested_max_position_pct": 95,
        "actions": [
            # Valid buy, but exceeds action cap -> adjusted
            {"symbol": "510300", "market": "cn", "action": "buy", "confidence": 0.8, "suggested_pct": 25, "target_weight_pct": 40, "reason": "ok"},
            # Holding weight already 35% >= 30% -> blocked
            {"symbol": "512480", "market": "cn", "action": "add", "confidence": 0.85, "suggested_pct": 10, "reason": "add"},
            # Non-held sell -> blocked
            {"symbol": "QQQ", "market": "us", "action": "sell", "confidence": 0.9, "suggested_pct": 10, "reason": "sell"},
            # Unknown symbol -> blocked
            {"symbol": "FAKE999", "market": "cn", "action": "buy", "confidence": 0.9, "suggested_pct": 10, "reason": "hallucination"},
        ],
    }
    risk_data = {"veto_symbols": []}
    actions, notes, max_pos = apply_hard_guardrails(
        chair_data=chair_data,
        risk_data=risk_data,
        context=context,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
        enforce_open_market=True,
    )
    assert max_pos == 90.0
    by_sym = {a["symbol"]: a for a in actions}
    assert by_sym["510300"]["guardrail_status"] == "adjusted"
    assert by_sym["510300"]["suggested_pct"] == 15.0
    assert by_sym["510300"]["target_weight_pct"] == 30.0
    assert by_sym["512480"]["guardrail_status"] == "blocked"
    assert by_sym["QQQ"]["guardrail_status"] == "blocked"
    assert by_sym["FAKE999"]["guardrail_status"] == "blocked"
    assert len(notes) >= 4

    # Risk officer veto test
    actions2, _, _ = apply_hard_guardrails(
        chair_data={"actions": [{"symbol": "510300", "market": "cn", "action": "buy", "confidence": 0.9, "suggested_pct": 10}]},
        risk_data={"veto_symbols": [{"symbol": "510300", "market": "cn", "reason": "短期跌破关键支撑"}]},
        context=context,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
    )
    assert actions2[0]["guardrail_status"] == "blocked"
    assert "风控官否决" in actions2[0]["guardrail_note"]

    # Deep-trapped overweight holding: T-trade approved on A-share, blocked on off-exchange fund
    t_context = {
        "assets": [
            {
                "symbol": "000737",
                "market": "cn",
                "name": "北方铜业",
                "price": 9.64,
                "is_holding": True,
                "holding": {"weight_pct": 67.0, "pnl_pct": -41.46, "deep_trapped": True},
                "market_open": True,
            },
            {
                "symbol": "020603",
                "market": "fund",
                "name": "易方达红利低波联接",
                "price": 1.1134,
                "is_holding": True,
                "holding": {"weight_pct": 16.0, "pnl_pct": -1.5},
                "market_open": True,
            },
        ]
    }
    actions3, _, _ = apply_hard_guardrails(
        chair_data={
            "actions": [
                {"symbol": "000737", "market": "cn", "action": "t_trade", "confidence": 0.78, "suggested_pct": 10, "t_buy_ref": "9.34", "t_sell_ref": "9.85", "reason": "深套重仓利用底仓做T降本"},
                {"symbol": "020603", "market": "fund", "action": "t_trade", "confidence": 0.80, "suggested_pct": 10, "reason": "场外基金误建议做T"},
            ]
        },
        risk_data={"veto_symbols": []},
        context=t_context,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
    )
    by_sym3 = {a["symbol"]: a for a in actions3}
    assert by_sym3["000737"]["guardrail_status"] == "approved"
    assert by_sym3["000737"]["t_buy_ref"] == "9.34"
    assert by_sym3["000737"]["t_sell_ref"] == "9.85"
    assert by_sym3["020603"]["guardrail_status"] == "blocked"
    assert "不支持日内做T" in by_sym3["020603"]["guardrail_note"]

    # Backfill t_buy_ref / t_sell_ref / t_buyback_ref from intraday_t when LLM leaves them empty
    t_context["assets"][0]["intraday_t"] = {
        "suitable": True,
        "buy_range": "9.30~9.42",
        "sell_range": "9.78~9.90",
        "buyback_target": 9.6,
    }
    actions4, _, _ = apply_hard_guardrails(
        chair_data={
            "actions": [
                {"symbol": "000737", "market": "cn", "action": "t_trade", "confidence": 0.80, "suggested_pct": 10, "reason": "日内做T降本"},
            ]
        },
        risk_data={"veto_symbols": []},
        context=t_context,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
    )
    assert actions4[0]["guardrail_status"] == "approved"
    assert actions4[0]["t_buy_ref"] == "9.30~9.42"
    assert actions4[0]["t_sell_ref"] == "9.78~9.90"
    assert actions4[0]["t_buyback_ref"] == "9.6"
    bstore.close()


def test_brain_api_end_to_end_and_outcome_tracking(tmp_path: Path):
    prices = {"510300": 3.80, "QQQ": 500.0}

    async def fake_fetcher(_client, symbol: str, market: str):
        p = prices.get(symbol, 10.0)
        return Quote(symbol=symbol, market=market, name=symbol, price=p, change_pct=1.2, date="2026-06-15")

    async def fake_bars(_client, symbol: str, market: str, days: int):
        base = prices.get(symbol, 10.0)
        return [
            Bar(date=f"2026-04-{(i % 28) + 1:02d}", open=base * 0.98, high=base * 1.02, low=base * 0.96, close=base * (0.95 + i * 0.001), volume=10000)
            for i in range(45)
        ]

    created_clients: list[FakeLLMClient] = []

    def fake_llm_factory(llm_cfg: LLMConfig) -> LLMClient:
        c = FakeLLMClient(llm_cfg)
        created_clients.append(c)
        return c

    app = create_app(
        Config(data_dir=tmp_path, admin_password=""),
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars,
        llm_client_factory=fake_llm_factory,
        worker=False,
    )
    with TestClient(app) as client:
        # Seed a real holding (QQQ) and watchlist item (510300)
        r_hold = client.post("/api/holdings", json={
            "symbol": "QQQ", "market": "us", "name": "纳斯达克100", "shares": 10, "avg_cost": 450.0,
        })
        assert r_hold.status_code == 200
        r_watch = client.post("/api/items", json={
            "symbol": "510300", "market": "cn", "name": "沪深300ETF",
        })
        assert r_watch.status_code == 200

        # Configure LLM
        r_cfg = client.post("/api/brain/config", json={
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-secret-test-key-9999",
            "llm_model": "deepseek-chat",
            "auto_enabled": True,
            "interval_minutes": 30,
            "push_bark": False,
        })
        assert r_cfg.status_code == 200
        cfg_data = r_cfg.json()["config"]
        assert cfg_data["llm_configured"] is True
        assert cfg_data["has_api_key"] is True
        assert "secret" not in cfg_data["llm_api_key_masked"]

        # Test connectivity
        r_test = client.post("/api/brain/test-llm", json={})
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True

        # Trigger committee run
        r_run = client.post("/api/brain/run", json={"refresh_quotes": True, "push_bark": False})
        assert r_run.status_code == 200
        run = r_run.json()["run"]
        assert run["status"] == "succeeded"
        assert run["actionable_count"] == 2
        assert run["suggested_max_position_pct"] == 90.0  # capped by min_cash_pct=10
        assert run["total_tokens"] == 800  # 4 LLM calls * 200 tokens
        by_sym = {a["symbol"]: a for a in run["final_actions"]}
        assert by_sym["510300"]["guardrail_status"] == "adjusted"
        assert by_sym["510300"]["suggested_pct"] == 15.0
        assert by_sym["QQQ"]["guardrail_status"] == "approved"

        # /api/state should echo latest AI decision onto matching holding (QQQ)
        r_state = client.get("/api/state")
        assert r_state.status_code == 200
        qqq_holding = next(h for h in r_state.json()["holdings"] if h["symbol"] == "QQQ")
        assert qqq_holding["ai_decision"] is not None
        assert qqq_holding["ai_decision"]["action"] == "reduce"
        assert qqq_holding["ai_decision"]["run_id"] == run["id"]

        # Simulate subsequent market move: 510300 rises (+5%), QQQ falls (-4%) -> both hit!
        prices["510300"] = 3.99
        prices["QQQ"] = 480.0
        r_out = client.post("/api/brain/refresh-outcomes")
        assert r_out.status_code == 200
        perf = r_out.json()["performance"]
        assert perf["evaluated_signals"] == 2
        assert perf["hit_count"] == 2
        assert perf["hit_rate_pct"] == 100.0
        assert perf["avg_buy_return_pct"] == 5.0
        assert perf["avg_sell_avoided_pct"] == 4.0


@pytest.mark.asyncio
async def test_scheduler_respects_market_hours_and_interval(tmp_path: Path):
    async def fake_fetcher(_client, symbol: str, market: str):
        return Quote(symbol=symbol, market=market, name=symbol, price=3.9, change_pct=0.5, date="2026-06-15")

    async def fake_bars(_client, symbol: str, market: str, days: int):
        return [Bar(date=f"2026-05-{(i % 28) + 1:02d}", open=3.8, high=4.0, low=3.7, close=3.85, volume=1000) for i in range(40)]

    app = create_app(
        Config(data_dir=tmp_path, admin_password=""),
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars,
        llm_client_factory=lambda cfg: FakeLLMClient(cfg),
        worker=False,
    )
    async with app.router.lifespan_context(app):
        store = app.state.store
        bstore: BrainStore = app.state.brain_store
        sched = app.state.brain_scheduler

        store.create_item({"symbol": "510300", "market": "cn", "name": "沪深300ETF"}, user_id=1)
        bstore.save_config(
            {
                "llm_base_url": "https://api.deepseek.com/v1",
                "llm_api_key": "sk-test",
                "llm_model": "deepseek-chat",
                "auto_enabled": True,
                "interval_minutes": 30,
                "push_bark": False,
            },
            user_id=1,
        )

        # Saturday 10:30 Beijing time -> CN market closed -> should NOT trigger
        sat_dt = datetime(2026, 6, 13, 10, 30, tzinfo=timezone(timedelta(hours=8)))
        res_closed = await sched.tick_once(now_ts=1_780_000_000.0, now_dt=sat_dt)
        assert res_closed == []

        # Monday 10:30 Beijing time -> CN market open -> triggers once
        mon_dt = datetime(2026, 6, 15, 10, 30, tzinfo=timezone(timedelta(hours=8)))
        res_open = await sched.tick_once(now_ts=1_780_000_000.0, now_dt=mon_dt)
        assert res_open == [1]

        # 5 minutes later -> still within 30-min interval -> skipped
        res_soon = await sched.tick_once(now_ts=1_780_000_300.0, now_dt=mon_dt)
        assert res_soon == []


def test_change_gate_skips_flat_market_and_triggers_on_significant_move():
    base_ctx = {
        "assets": [
            {
                "symbol": "000737",
                "market": "cn",
                "name": "北方铜业",
                "price": 10.00,
                "holding": {"shares": 2000},
                "indicators": {"trend": "震荡", "macd_state": "死叉区·零轴下"},
                "intraday_t": {"timing": "观望"},
                "rule_score": 50,
            }
        ]
    }
    last_run = {"created_at": 1_780_000_000.0, "context": base_ctx}

    # 1. Tiny 0.4% move within heartbeat -> SKIP
    flat_ctx = {
        "assets": [
            {**base_ctx["assets"][0], "price": 10.04}
        ]
    }
    ok, reason = evaluate_change_gate(flat_ctx, last_run, min_price_change_pct=1.5, heartbeat_minutes=240, now_ts=1_780_001_800.0)
    assert ok is False
    assert "跳过" in reason

    # 2. Price drops -2.0% >= 1.5% -> TRIGGER
    moved_ctx = {
        "assets": [
            {**base_ctx["assets"][0], "price": 9.80}
        ]
    }
    ok2, reason2 = evaluate_change_gate(moved_ctx, last_run, min_price_change_pct=1.5, heartbeat_minutes=240, now_ts=1_780_001_800.0)
    assert ok2 is True
    assert "价格变动" in reason2

    # 3. Intraday T-trade timing flips to low-buy -> TRIGGER even with small price move
    t_ctx = {
        "assets": [
            {**base_ctx["assets"][0], "price": 10.02, "intraday_t": {"timing": "触及低吸区间"}}
        ]
    }
    ok3, reason3 = evaluate_change_gate(t_ctx, last_run, min_price_change_pct=1.5, heartbeat_minutes=240, now_ts=1_780_001_800.0)
    assert ok3 is True
    assert "做T时机" in reason3

    # 4. Flat market but exceeded 240-min heartbeat -> TRIGGER
    ok4, reason4 = evaluate_change_gate(flat_ctx, last_run, min_price_change_pct=1.5, heartbeat_minutes=240, now_ts=1_780_000_000.0 + 250 * 60)
    assert ok4 is True
    assert "兜底周期" in reason4


@pytest.mark.asyncio
async def test_scheduler_smart_skips_when_market_is_flat(tmp_path: Path):
    cur_price = {"510300": 3.90}

    async def fake_fetcher(_client, symbol: str, market: str):
        return Quote(symbol=symbol, market=market, name="沪深300ETF", price=cur_price[symbol], change_pct=0.2, date="2026-06-15")

    async def fake_bars(_client, symbol: str, market: str, days: int):
        return [Bar(date=f"2026-05-{(i % 28) + 1:02d}", open=3.8, high=4.0, low=3.7, close=3.85, volume=1000) for i in range(40)]

    llm_invocations = 0

    def counting_factory(cfg: LLMConfig) -> LLMClient:
        nonlocal llm_invocations
        llm_invocations += 1
        return FakeLLMClient(cfg)

    app = create_app(
        Config(data_dir=tmp_path, admin_password=""),
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars,
        llm_client_factory=counting_factory,
        worker=False,
    )
    async with app.router.lifespan_context(app):
        store = app.state.store
        bstore: BrainStore = app.state.brain_store
        sched = app.state.brain_scheduler

        store.create_item({"symbol": "510300", "market": "cn", "name": "沪深300ETF"}, user_id=1)
        bstore.save_config(
            {
                "llm_base_url": "https://api.deepseek.com/v1",
                "llm_api_key": "sk-test",
                "llm_model": "deepseek-chat",
                "auto_enabled": True,
                "interval_minutes": 30,
                "min_price_change_pct": 1.5,
                "heartbeat_minutes": 240,
                "push_bark": False,
            },
            user_id=1,
        )

        mon_dt = datetime(2026, 6, 15, 10, 30, tzinfo=timezone(timedelta(hours=8)))
        # First tick -> no previous run -> invokes LLM
        t1 = 1_780_000_000.0
        assert await sched.tick_once(now_ts=t1, now_dt=mon_dt) == [1]
        assert llm_invocations == 1

        # 35 min later, price barely moved (+0.26%) -> smart skipped, 0 LLM calls!
        cur_price["510300"] = 3.91
        t2 = t1 + 35 * 60
        assert await sched.tick_once(now_ts=t2, now_dt=mon_dt) == []
        assert llm_invocations == 1
        cfg_after_skip = bstore.get_public_config(1)
        assert cfg_after_skip["skipped_count"] == 1
        assert "跳过" in cfg_after_skip["last_skip_reason"]

        # Another 35 min later, price jumps +2.5% -> triggers LLM!
        cur_price["510300"] = 4.00
        t3 = t2 + 35 * 60
        assert await sched.tick_once(now_ts=t3, now_dt=mon_dt) == [1]
        assert llm_invocations == 2


def test_ai_review_holding_recovery_plan_api(tmp_path: Path):
    async def fake_fetcher(_client, symbol: str, market: str):
        p = 9.64 if symbol == "000737" else 11.89
        return Quote(symbol=symbol, market=market, name=symbol, price=p, change_pct=-1.2, date="2026-06-15", vwap=9.59)

    async def fake_bars(_client, symbol: str, market: str, days: int):
        base = 9.64 if symbol == "000737" else 11.89
        return [
            Bar(date=f"2026-04-{(i % 28) + 1:02d}", open=base * 0.98, high=base * 1.03, low=base * 0.96, close=base * (0.97 + i * 0.001), volume=10000)
            for i in range(45)
        ]

    app = create_app(
        Config(data_dir=tmp_path, admin_password=""),
        fetcher=fake_fetcher,
        bars_fetcher=fake_bars,
        llm_client_factory=lambda cfg: FakeLLMClient(cfg),
        worker=False,
    )
    with TestClient(app) as client:
        r_cfg = client.post("/api/brain/config", json={
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-test",
            "llm_model": "deepseek-chat",
        })
        assert r_cfg.status_code == 200

        r_h1 = client.post("/api/holdings", json={
            "symbol": "000737", "market": "cn", "name": "北方铜业", "shares": 2000, "avg_cost": 16.467,
        })
        assert r_h1.status_code == 200
        hid = r_h1.json()["holding"]["id"]

        r_h2 = client.post("/api/holdings", json={
            "symbol": "601939", "market": "cn", "name": "建设银行", "shares": 400, "avg_cost": 12.058,
        })
        assert r_h2.status_code == 200

        r_rev = client.post(f"/api/brain/holdings/{hid}/review-recovery")
        assert r_rev.status_code == 200
        rev = r_rev.json()
        assert rev["ok"] is True
        assert rev["verdict"] == "switch"
        assert rev["recommended_plan_key"]
        assert rev["weight_pct"] > 60.0
        assert len(rev["action_steps"]) == 2
        assert rev["total_tokens"] == 200


def test_strategy_templates_and_fund_7day_guardrail(tmp_path: Path):
    from market_radar.strategies import is_template_applicable, templates_for_market

    fund_keys = {t["key"] for t in templates_for_market("fund")}
    cn_keys = {t["key"] for t in templates_for_market("cn")}

    # Fund templates exclude intraday/ATR/grid strategies and include smart_dca/fund_trailing
    assert "smart_dca" in fund_keys and "fund_trailing" in fund_keys
    assert "volatility_spike" not in fund_keys
    assert "donchian_breakout" not in fund_keys
    assert "smart_grid" not in fund_keys

    # Stock/ETF templates include exchange strategies and exclude fund-only strategies
    assert "volatility_spike" in cn_keys and "smart_grid" in cn_keys and "donchian_breakout" in cn_keys
    assert "smart_dca" not in cn_keys and "fund_trailing" not in cn_keys
    assert is_template_applicable("ma_cross", "fund") is True
    assert is_template_applicable("ma_cross", "cn") is True

    # Guardrail blocks normal sell/reduce on <7-day locked mutual fund, but allows stop_loss with warning
    bstore = BrainStore(tmp_path / "brain_7d.db")
    ctx = {
        "assets": [
            {
                "symbol": "020603",
                "market": "fund",
                "asset_group": "fund",
                "name": "易方达红利低波联接",
                "price": 1.11,
                "is_holding": True,
                "holding": {
                    "weight_pct": 16.0,
                    "pnl_pct": -1.5,
                    "fund_lots": {"free_shares": 0, "locked_shares": 4213.17, "any_free": False, "all_locked": True, "days_until_free": 4},
                },
                "market_open": True,
            }
        ]
    }
    cfg = {"min_confidence": 0.65, "max_single_weight_pct": 30.0, "max_single_action_pct": 15.0, "min_cash_pct": 10.0, "cooldown_minutes": 120}

    acts_reduce, _, _ = apply_hard_guardrails(
        chair_data={"actions": [{"symbol": "020603", "market": "fund", "action": "reduce", "confidence": 0.85, "suggested_pct": 10}]},
        risk_data={"veto_symbols": []},
        context=ctx,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
    )
    assert acts_reduce[0]["guardrail_status"] == "blocked"
    assert "1.5%惩罚费" in acts_reduce[0]["guardrail_note"]

    acts_sl, _, _ = apply_hard_guardrails(
        chair_data={"actions": [{"symbol": "020603", "market": "fund", "action": "stop_loss", "confidence": 0.85, "suggested_pct": 10}]},
        risk_data={"veto_symbols": []},
        context=ctx,
        brain_cfg=cfg,
        brain_store=bstore,
        user_id=1,
    )
    assert acts_sl[0]["guardrail_status"] == "adjusted"
    assert "1.5%惩罚费" in acts_sl[0]["guardrail_note"]
    bstore.close()


def test_ai_holding_diagnose_single_and_all_with_guardrails(tmp_path: Path):
    """POST /api/brain/holdings/{id}/diagnose and /diagnose-all work for any holding, persist, and enforce guardrails."""
    from datetime import date, timedelta

    class _StubDiagLLM:
        def __init__(self, cfg):
            self.config = cfg

        async def complete_json(self, system_prompt: str, user_prompt: str) -> LLMResult:
            if "组合配置与风控总监" in system_prompt:
                data = {
                    "overall_stance": "rebalance_needed",
                    "overall_label": "结构偏重周期 · 建议控仓再平衡",
                    "confidence": 0.84,
                    "overall_summary": "A股占比超过80%且单票北方铜业集中度偏高，场外红利低波基金发挥压舱石作用。",
                    "a_share_view": {
                        "stance": "cautious",
                        "label": "周期深套重仓 · 逢反弹控仓",
                        "summary": "建行稳健持有，北方铜业单票超仓且深套，需逢反弹分批减仓降集中度。",
                        "actions": ["北方铜业反弹分批减仓并配合底仓做T", "建设银行继续持有底仓"],
                    },
                    "fund_view": {
                        "stance": "bullish",
                        "label": "红利低波防御 · 严守7天红线",
                        "summary": "场外红利低波基金波动率低，当前份额未满7天禁止赎回。",
                        "actions": ["等待满7天免罚期，后续按低位定投节奏配置", "尝试日内做T（此条应被护栏过滤）"],
                    },
                    "rebalance_suggestions": ["A股高波标的反弹回笼资金后，逐步增配稳健宽基或红利低波基金"],
                    "risk_warning": "单票集中度超30%上限，注意有色板块剧烈波动风险。",
                }
                return LLMResult(data=data, raw_text="{}", model=self.config.model, total_tokens=220, latency_ms=120)
            # Try to suggest 'add' on overweight stock and 'sell' on <7d locked fund to verify guardrails
            if "000737" in user_prompt:
                data = {
                    "action": "add",
                    "action_label": "逢低加仓",
                    "stance": "cautious",
                    "confidence": 0.78,
                    "rule_assessment": "adjust",
                    "summary": "北方铜业已深度回撤，建议先控仓观察反弹减仓机会。",
                    "reasons": ["单票占比过高", "52周回撤超50%"],
                    "action_plan": ["反弹至10.8附近分批减仓25%", "严控单票仓位上限"],
                    "risk_warning": "有色周期波动极大",
                    "suggested_take_profit_pct": 25.0,
                    "suggested_stop_loss_pct": 12.0,
                }
            elif "020603" in user_prompt:
                data = {
                    "action": "sell",
                    "action_label": "清仓卖出",
                    "stance": "neutral",
                    "confidence": 0.72,
                    "rule_assessment": "agree",
                    "summary": "红利低波基金微幅回撤，属于正常波动。",
                    "reasons": ["低波动防御资产"],
                    "action_plan": ["满7天后继续观察定投节奏"],
                    "risk_warning": "注意7天1.5%赎回费",
                    "suggested_take_profit_pct": 10.0,
                    "suggested_stop_loss_pct": 6.0,
                }
            else:
                data = {
                    "action": "hold",
                    "action_label": "继续持有",
                    "stance": "bullish",
                    "confidence": 0.81,
                    "rule_assessment": "override",
                    "summary": "建设银行属高股息稳健资产，微幅回撤无需因价格分位恐慌。",
                    "reasons": ["红利低波属性", "回撤幅度极小"],
                    "action_plan": ["继续持有底仓，等待股息与趋势修复"],
                    "risk_warning": "关注大盘风格切换",
                    "suggested_take_profit_pct": 14.0,
                    "suggested_stop_loss_pct": 8.0,
                }
            return LLMResult(data=data, raw_text="{}", model=self.config.model, total_tokens=150, latency_ms=100)

    quotes = {
        ("000737", "cn"): Quote("000737", "cn", "北方铜业", 9.86, 1.5, "CNY"),
        ("601939", "cn"): Quote("601939", "cn", "建设银行", 12.20, 0.5, "CNY"),
        ("020603", "fund"): Quote("020603", "fund", "易方达中证红利低波动ETF联接C", 1.11, -0.3, "CNY"),
    }

    async def _fetcher(_client, sym: str, mkt: str) -> Quote:
        return quotes[(sym.upper(), mkt)]

    async def _bars_fetcher(_client, sym: str, mkt: str, days: int = 1300) -> list[Bar]:
        px = quotes[(sym.upper(), mkt)].price
        return [Bar(f"2026-11-{i:02d}", px, px * 1.02, px * 0.98, px, 500000.0) for i in range(1, 25)]

    cfg = Config(data_dir=tmp_path / "data_ai_diag", admin_password="", session_secret="test-secret")
    app = create_app(cfg, fetcher=_fetcher, bars_fetcher=_bars_fetcher, llm_client_factory=_StubDiagLLM, worker=False)

    with TestClient(app) as client:
        client.post("/api/brain/config", json={
            "llm_base_url": "https://api.deepseek.com/v1",
            "llm_api_key": "sk-test",
            "llm_model": "deepseek-chat",
            "max_single_weight_pct": 30.0,
        })

        h1 = client.post("/api/holdings", json={
            "symbol": "000737", "market": "cn", "name": "北方铜业", "shares": 2000, "avg_cost": 16.467,
        }).json()["holding"]
        h2 = client.post("/api/holdings", json={
            "symbol": "601939", "market": "cn", "name": "建设银行", "shares": 400, "avg_cost": 12.058,
        }).json()["holding"]
        buy_2d_ago = (date.today() - timedelta(days=2)).isoformat()
        h3 = client.post("/api/holdings", json={
            "symbol": "020603", "market": "fund", "name": "易方达中证红利低波动ETF联接C",
            "shares": 4000, "avg_cost": 1.13, "buy_date": buy_2d_ago,
        }).json()["holding"]

        # Refresh quotes so last_price is populated
        assert client.post("/api/holdings/refresh").status_code == 200

        # 1. Single holding diagnose works even on a profitable holding (601939 @ 12.20 vs 12.058)
        r_single = client.post(f"/api/brain/holdings/{h2['id']}/diagnose")
        assert r_single.status_code == 200
        d2 = r_single.json()["diagnosis"]
        assert d2["action"] == "hold"
        assert d2["pnl_pct"] > 0
        assert d2["style_label"] == "红利/低波稳健"

        # 2. Batch diagnose-all runs on all 3 holdings & enforces hard guardrails
        r_all = client.post("/api/brain/holdings/diagnose-all")
        assert r_all.status_code == 200
        all_data = r_all.json()
        assert all_data["count"] == 3
        by_sym = {d["symbol"]: d for d in all_data["diagnoses"]}
        # Overweight 000737 'add' must be blocked to 'hold'
        assert by_sym["000737"]["action"] == "hold"
        assert any("超上限" in n for n in by_sym["000737"]["guardrail_notes"])
        # <7-day locked fund 020603 'sell' must be blocked to 'hold'
        assert by_sym["020603"]["action"] == "hold"
        assert any("7天" in n for n in by_sym["020603"]["guardrail_notes"])

        # 3. Persisted diagnoses appear automatically in /api/state (both per-holding and portfolio-level)
        assert all_data["portfolio_diagnosis"] is not None
        pd = all_data["portfolio_diagnosis"]
        assert pd["overall_stance"] == "rebalance_needed"
        assert pd["breakdown"]["a_share"]["count"] == 2
        assert pd["breakdown"]["fund"]["count"] == 1
        assert pd["breakdown"]["a_share"]["weight_pct"] + pd["breakdown"]["fund"]["weight_pct"] == pytest.approx(100.0, abs=0.2)
        assert pd["a_share_view"]["label"]
        assert pd["fund_view"]["label"]
        # Fund intraday T guardrail must filter out the bogus intraday T suggestion
        assert all("日内做T" not in a for a in pd["fund_view"]["actions"])

        # 4. Direct portfolio diagnosis endpoint works independently
        r_port = client.post("/api/brain/holdings/diagnose-portfolio")
        assert r_port.status_code == 200
        assert r_port.json()["portfolio_diagnosis"]["overall_label"] == "结构偏重周期 · 建议控仓再平衡"

        st = client.get("/api/state").json()
        state_by_id = {h["id"]: h for h in st["holdings"]}
        assert state_by_id[h1["id"]]["ai_holding_diagnosis"] is not None
        assert state_by_id[h2["id"]]["ai_holding_diagnosis"]["action"] == "hold"
        assert state_by_id[h3["id"]]["ai_holding_diagnosis"]["action"] == "hold"
        assert st["portfolio_ai_diagnosis"] is not None
        assert st["portfolio_ai_diagnosis"]["breakdown"]["a_share"]["count"] == 2
        assert st["portfolio_ai_diagnosis"]["breakdown"]["fund"]["count"] == 1
