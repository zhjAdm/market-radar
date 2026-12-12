"""FastAPI router for quantitative research snapshots, index valuation, and backtest runs (V0.1b + V0.2)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime

from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Request

from ..providers import _em_client
from .data import (
    DEFAULT_REAL_ETF_POOL,
    SnapshotStore,
    build_controlled_sample_snapshot,
    fetch_and_freeze_real_etf_snapshot,
)
from .engine import BacktestEngine, RunConfig
from .watch import run_watch
from .models import Board, CN_TZ, D, FillPriceMode
from .repository import QuantRepository, render_markdown_report
from .strategies_v01 import build_buy_and_hold_plan, build_regular_dca_plan
from .v02_rotation import EtfRotationConfig, run_etf_rotation_with_benchmark
from .v02_smart_dca import SmartDcaConfig, run_smart_dca_with_benchmark
from .v02_valuation import (
    build_controlled_index_valuations,
    build_v02_etf_rotation_snapshot,
    compute_valuation_summary,
)
from .v03_factors import (
    FACTOR_REGISTRY,
    MultiFactorConfig,
    build_v03_ashare_multifactor_bundle,
    evaluate_factor_lab,
    run_multifactor_selection_with_benchmark,
)


def build_quant_router(require_auth: Callable[[Request], dict]) -> APIRouter:
    router = APIRouter(prefix="/api/quant", tags=["quant"])

    def _stores(request: Request) -> tuple[SnapshotStore, QuantRepository]:
        return request.app.state.quant_snapshots, request.app.state.quant_repo

    @router.get("/snapshots")
    async def list_snapshots(request: Request):
        require_auth(request)
        snap_store, _ = _stores(request)
        return {"snapshots": snap_store.list_snapshots()}

    @router.post("/snapshots/seed-controlled")
    async def seed_controlled_snapshot(request: Request):
        require_auth(request)
        snap_store, _ = _stores(request)
        m1 = snap_store.save(build_controlled_sample_snapshot(), overwrite=True)
        m2 = snap_store.save(build_v02_etf_rotation_snapshot(), overwrite=True)
        v3_snap, _, _ = build_v03_ashare_multifactor_bundle()
        m3 = snap_store.save(v3_snap, overwrite=True)
        return {"ok": True, "snapshots": [m1, m2, m3]}

    @router.post("/snapshots/fetch-real-etf")
    async def fetch_real_etf_snapshot(request: Request):
        require_auth(request)
        snap_store, _ = _stores(request)
        body: dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                body = await request.json()
        except Exception:
            pass
        days = min(max(60, int(body.get("days", 1300))), 2600)
        raw_syms = body.get("symbols")
        if raw_syms:
            default_boards = dict(DEFAULT_REAL_ETF_POOL)
            etf_pool = tuple(
                (str(s).strip(), default_boards.get(str(s).strip(), Board.ETF_STOCK))
                for s in raw_syms
                if str(s).strip()
            )
        else:
            etf_pool = DEFAULT_REAL_ETF_POOL
        client = _em_client(request.app.state.engine.client)
        try:
            meta = await fetch_and_freeze_real_etf_snapshot(
                client,
                snap_store,
                etf_pool=etf_pool,
                days=days,
                snapshot_id=body.get("snapshot_id"),
                dividends=body.get("dividends"),
            )
        except Exception as exc:
            raise HTTPException(400, f"拉取真实 ETF 快照失败：{exc}") from None
        return {"ok": True, "snapshot": meta}

    @router.get("/valuation")
    async def get_index_valuation(request: Request, as_of: str | None = None):
        require_auth(request)
        try:
            d = date.fromisoformat(as_of) if as_of else date(2026, 6, 30)
        except ValueError as exc:
            raise HTTPException(400, f"无效的日期格式: {exc}") from None
        as_of_dt = datetime(d.year, d.month, d.day, 15, 0, tzinfo=CN_TZ)
        series_map = build_controlled_index_valuations()
        items = []
        for _, recs in sorted(series_map.items()):
            summary = compute_valuation_summary(recs, as_of_dt)
            if summary is not None:
                items.append(summary.to_dict())
        return {
            "as_of": d.isoformat(),
            "data_nature": "synthetic",
            "indices": items,
        }

    @router.get("/factors")
    async def list_factors(request: Request):
        require_auth(request)
        return {
            "factors": [
                {
                    "key": f.key,
                    "name": f.name,
                    "family": f.family,
                    "formula": f.formula,
                    "data_dependency": f.data_dependency,
                    "warmup_days": f.warmup_days,
                }
                for f in FACTOR_REGISTRY.values()
            ]
        }

    @router.post("/factor-lab")
    async def run_factor_lab(request: Request):
        require_auth(request)
        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            raise HTTPException(400, "无效的 JSON 请求体") from None

        factor_key = str(body.get("factor_key") or "quality_roe").strip()
        if factor_key not in FACTOR_REGISTRY:
            raise HTTPException(400, f"未知因子: {factor_key}")
        try:
            start_d = date.fromisoformat(str(body.get("start_date", "2025-11-03")))
            end_d = date.fromisoformat(str(body.get("end_date", "2026-06-30")))
            fwd_days = min(max(3, int(body.get("forward_days", 10))), 60)
            quantiles = min(max(3, int(body.get("quantiles", 5))), 5)
            neutralize = bool(body.get("neutralize", True))
        except Exception as exc:
            raise HTTPException(400, f"参数无效: {exc}") from None

        snap, fundamentals, members = build_v03_ashare_multifactor_bundle()
        res = evaluate_factor_lab(
            factor_key,
            snap,
            fundamentals,
            members,
            start_date=start_d,
            end_date=end_d,
            forward_days=fwd_days,
            quantiles=quantiles,
            neutralize=neutralize,
        )
        return {"ok": True, "data_nature": snap.data_nature, "result": res}

    @router.get("/runs")
    async def list_runs(request: Request, limit: int = 50):
        require_auth(request)
        _, repo = _stores(request)
        return {"runs": repo.list_runs(limit=min(max(1, limit), 200))}

    @router.get("/runs/{run_id}")
    async def get_run(request: Request, run_id: str):
        require_auth(request)
        _, repo = _stores(request)
        run = repo.get_run(run_id)
        if not run:
            raise HTTPException(404, f"回测记录不存在: {run_id}")
        return {"run": run}

    @router.post("/runs")
    async def submit_run(request: Request):
        require_auth(request)
        snap_store, repo = _stores(request)
        try:
            body: dict[str, Any] = await request.json()
        except Exception:
            raise HTTPException(400, "无效的 JSON 请求体") from None

        idempotency_key = body.get("idempotency_key")
        if idempotency_key:
            existing_id = repo.get_run_id_by_idempotency_key(str(idempotency_key))
            if existing_id:
                existing = repo.get_run(existing_id)
                return {"ok": True, "idempotent_replay": True, "run_id": existing_id, "run": existing}

        snapshot_id = str(body.get("snapshot_id") or "").strip()
        if not snapshot_id:
            raise HTTPException(400, "缺少 snapshot_id")
        try:
            snapshot, quality = snap_store.load(snapshot_id)
        except FileNotFoundError:
            raise HTTPException(404, f"数据快照不存在: {snapshot_id}") from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

        try:
            start_d = date.fromisoformat(str(body["start_date"]))
            end_d = date.fromisoformat(str(body["end_date"]))
            initial_cash = D(body.get("initial_cash", "100000"))
        except Exception as exc:
            raise HTTPException(400, f"起止日期或初始资金无效: {exc}") from None

        strategy = str(body.get("strategy") or "buy_and_hold").strip()
        params = body.get("params") or {}
        fill_mode = FillPriceMode(str(body.get("fill_price_mode", "next_open")))
        degradation = tuple(quality.get("degradation_notes", ()))
        idle_rate_pct = D(body.get("idle_cash_annual_rate_pct", "0"))
        idle_rate = idle_rate_pct / D("100") if idle_rate_pct > D("0") else D("0")
        cfg = RunConfig(
            run_name=str(body.get("run_name") or f"{strategy}_{snapshot_id}"),
            start_date=start_d,
            end_date=end_d,
            initial_cash=initial_cash,
            fill_price_mode=fill_mode,
            slippage_bps=D(body.get("slippage_bps", "0")),
            max_participation_rate=D(body.get("max_participation_rate", "0.05")),
            idle_cash_annual_rate=idle_rate,
            rule_overrides={k: D(v) for k, v in (body.get("rule_overrides") or {}).items()},
            degradation_notes=degradation,
        )

        extra_out: dict[str, Any] = {}
        verification_level = "L1"
        strategy_params_saved: dict[str, Any] = dict(params)

        try:
            if strategy == "watch_template":
                report, strategy_params_saved = run_watch(snapshot, cfg, params)
                verification_level = "L2"
            elif strategy == "buy_and_hold":
                raw_alloc = params.get("allocations") or {}
                if not raw_alloc:
                    raise ValueError("buy_and_hold 必须提供 params.allocations")
                allocations = {str(k): D(v) for k, v in raw_alloc.items()}
                plan = build_buy_and_hold_plan(snapshot, allocations, start_d, end_d, initial_cash)
                strategy_params_saved = plan.params
                report = BacktestEngine(snapshot, cfg).run(plan.signals)

            elif strategy == "regular_dca":
                iid = str(params.get("instrument_id") or "")
                if iid not in snapshot.instruments:
                    raise ValueError(f"快照中不存在标的: {iid}")
                amt = D(params.get("amount_per_period", "1000"))
                plan = build_regular_dca_plan(
                    snapshot,
                    iid,
                    start_d,
                    end_d,
                    amt,
                    frequency=str(params.get("frequency", "monthly")),
                    day_of_month=int(params.get("day_of_month", 1)),
                    weekday=int(params.get("weekday", 0)),
                    on_blocked=str(params.get("on_blocked", "defer")),
                )
                strategy_params_saved = plan.params
                report = BacktestEngine(snapshot, cfg).run(
                    plan.signals, external_cash_flows=plan.external_cash_flows
                )

            elif strategy == "etf_rotation":
                pool = tuple(str(x) for x in (params.get("pool_instrument_ids") or []))
                rot_cfg = EtfRotationConfig(
                    pool_instrument_ids=pool,
                    lookback_days=int(params.get("lookback_days", 20)),
                    rebalance_freq=str(params.get("rebalance_freq", "monthly")),
                    top_k=int(params.get("top_k", 2)),
                    ma_trend_filter=int(params.get("ma_trend_filter", 20)),
                    min_listing_days=int(params.get("min_listing_days", 20)),
                    min_avg_volume=D(params.get("min_avg_volume", "0")),
                )
                res = run_etf_rotation_with_benchmark(snapshot, cfg, rot_cfg)
                report = res["report"]
                verification_level = res["verification_level"]
                extra_out["rebalance_log"] = res["rebalance_log"]
                extra_out["unfilled_orders"] = res["unfilled_orders"]
                if params.get("validate_tail"):
                    days = sorted({d for iid, d in snapshot.bars if start_d <= d <= end_d
                                   and (not pool or iid in pool)})
                    if len(days) < 100:
                        raise ValueError("留出验证至少需要 100 个交易日")
                    cut = days[len(days) * 4 // 5]
                    tail = run_etf_rotation_with_benchmark(
                        snapshot, replace(cfg, start_date=cut), rot_cfg
                    )["report"]
                    report.metrics.update(holdout_start=cut.isoformat(),
                                          holdout_return_pct=tail.metrics["total_return_pct"],
                                          holdout_benchmark_pct=tail.metrics["benchmark_return_pct"],
                                          holdout_excess_pct=tail.metrics["excess_return_pct"],
                                          holdout_drawdown_pct=tail.metrics["max_drawdown_pct"])

            elif strategy == "smart_dca":
                iid = str(params.get("instrument_id") or "")
                if iid not in snapshot.instruments:
                    raise ValueError(f"快照中不存在标的: {iid}")
                mode = str(params.get("mode", "ma_deviation"))
                dca_cfg = SmartDcaConfig(
                    instrument_id=iid,
                    base_amount=D(params.get("base_amount", "2000")),
                    mode=mode,
                    frequency=str(params.get("frequency", "monthly")),
                    day_of_month=int(params.get("day_of_month", 1)),
                    weekday=int(params.get("weekday", 0)),
                    ma_period=int(params.get("ma_period", 20)),
                    low_pct=D(params.get("low_pct", "3")),
                    deep_pct=D(params.get("deep_pct", "8")),
                    high_pct=D(params.get("high_pct", "5")),
                    on_blocked=str(params.get("on_blocked", "defer")),
                )
                val_recs = None
                if mode == "valuation_percentile":
                    val_idx = str(params.get("valuation_index", "INDEX:000300"))
                    val_recs = build_controlled_index_valuations().get(val_idx)
                res = run_smart_dca_with_benchmark(snapshot, cfg, dca_cfg, valuation_records=val_recs)
                report = res["report"]
                verification_level = res["verification_level"]
                extra_out["schedule_log"] = res["schedule_log"]

            elif strategy == "multifactor_a_share":
                raw_weights = params.get("factor_weights") or {"value_ep": 0.4, "quality_roe": 0.4, "low_vol_20d": 0.2}
                fweights = {str(k): float(v) for k, v in raw_weights.items() if float(v) != 0}
                mf_cfg = MultiFactorConfig(
                    factor_weights=fweights,
                    top_n=int(params.get("top_n", 3)),
                    rebalance_freq=str(params.get("rebalance_freq", "monthly")),
                    neutralize=bool(params.get("neutralize", True)),
                )
                _, fundamentals, members = build_v03_ashare_multifactor_bundle()
                res = run_multifactor_selection_with_benchmark(
                    snapshot, fundamentals, members, cfg, mf_cfg
                )
                report = res["report"]
                verification_level = res["verification_level"]
                extra_out["rebalance_log"] = res["rebalance_log"]

            else:
                raise ValueError(f"暂不支持的策略类型: {strategy}")
        except Exception as exc:
            raise HTTPException(400, str(exc)) from None

        report.metrics["snapshot_checksum"] = quality["checksum"]
        run_id = repo.save_run(
            report,
            strategy_name=strategy,
            strategy_params=strategy_params_saved,
            verification_level=verification_level,
            idempotency_key=str(idempotency_key) if idempotency_key else None,
        )
        md = render_markdown_report(
            report, strategy_name=strategy, verification_level=verification_level
        )
        return {
            "ok": True,
            "idempotent_replay": False,
            "run_id": run_id,
            "verification_level": verification_level,
            "fingerprint": report.fingerprint(),
            "metrics": report.metrics,
            "markdown_report": md,
            **extra_out,
        }

    return router
