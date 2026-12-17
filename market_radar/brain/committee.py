"""Multi-role AI Investment Committee (Technical + Valuation + Risk -> Chair) and hard guardrails."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any

from .. import indicators
from ..engine import market_status
from ..experience import ai_lessons, recall
from ..tracking import reviews
from ..history import merge_live_bar
from ..providers import MARKETS, Quote, compute_percentile
from ..recommend import (
    advise_holding_action,
    classify_holding_profile,
    diagnose_losing_holding,
    enrich_intraday_snapshot,
    evaluate_intraday_t,
    score_item,
)
from .llm import LLMClient, LLMResult
from .store import ACTIONABLE_ACTIONS, BUY_ACTIONS, SELL_ACTIONS, T_TRADE_ACTIONS, BrainStore, action_direction

ACTION_LABELS: dict[str, str] = {
    "buy": "建仓买入",
    "add": "逢低加仓",
    "sell": "清仓卖出",
    "reduce": "分批减仓",
    "take_profit": "止盈落袋",
    "stop_loss": "止损离场",
    "t_trade": "做T降本",
    "hold": "继续观望",
}

TECHNICAL_SYSTEM_PROMPT = """你是一家专业全市场投资机构的【技术面分析师】。
请严格区分两类资产采用不同分析框架：
- 股票/场内ETF (asset_group="exchange")：重点分析均线趋势、MACD、RSI、KDJ、布林带%B、ADX、日内涨跌幅、分时均价与做T波段位置；
- 场外公募基金 (asset_group="fund")：仅基于每日收盘净值与中长期均线/RSI/布林带判断中期趋势与低吸节奏，禁止按日内高频波段视角分析。
不要编造输入中不存在的数据。
请仅输出合法的 JSON 对象，格式如下：
{
  "summary": "1-2句话总结当前整体技术面结构与强弱分化",
  "market_bias": "bullish|neutral|bearish",
  "picks": [
    {
      "symbol": "代码",
      "market": "cn|fund|hk|us|commodity|fx",
      "stance": "bullish|neutral|bearish",
      "score": 0到100整数,
      "key_signals": ["简短指标依据1", "简短指标依据2"],
      "comment": "一句话技术面结论"
    }
  ]
}"""

VALUATION_SYSTEM_PROMPT = """你是一家专业全市场投资机构的【估值与基本面分析师】。
请严格区分两类资产的评估重点：
- 股票/场内ETF (asset_group="exchange")：结合近5年价格分位、PE/PB估值与行业轮动景气度评估买卖赔率；
- 场外公募基金 (asset_group="fund")：侧重中长期价格分位、年线偏离度与智能定投性价比（适合低位分批定投/回撤加仓、高位止盈或转换，不适合短线频繁进出）。
不要编造输入中不存在的财报数字。
请仅输出合法的 JSON 对象，格式如下：
{
  "summary": "1-2句话总结当前整体估值水位与跨市场配置性价比",
  "allocation_view": "当前更适合进攻、均衡还是防御配置",
  "picks": [
    {
      "symbol": "代码",
      "market": "cn|fund|hk|us|commodity|fx",
      "stance": "undervalued|fair|overvalued",
      "score": 0到100整数,
      "comment": "一句话估值与性价比结论"
    }
  ]
}"""

RISK_SYSTEM_PROMPT = """你是一家专业全市场投资机构的【首席风控官 (CRO)】。
你的职责是保护本金、控制回撤、防止追高和过度集中，并对深套持仓提供务实的减亏解套风控约束。
请重点审视并严格区分股票/ETF与场外基金的风控规则：
1. 当前各持仓的仓位集中度（若单标的占比超过风控上限，必须严禁继续大举补仓，并建议逢反弹分批减仓降集中度）；
2. 对已深套（浮亏超 20%）的持仓，不要机械照搬 -8% 普通止损线喊“一键清仓”，而应区分：股票/ETF优先做T降本+反弹减仓；场外基金优先控制定投节奏+低位分批摊薄；
3. 场外公募基金 (asset_group="fund") 必须严格检查 fund_lots 持有天数：未满 7 天赎回将收取 1.5% 惩罚性费率，严禁对未满 7 天份额建议普通卖出或短线减仓；
4. 高位超买标的的追高风险、单边下跌标的的接飞刀风险、A股 T+1 与非交易时段风险。
对于风险明显过大、绝不应新建仓或加仓的标的（含仓位已严重超标的深套重仓股），放入 veto_symbols（一票否决买入清单）。
请仅输出合法的 JSON 对象，格式如下：
{
  "summary": "1-2句话总结当前组合最核心的风险点与仓位建议",
  "risk_level": "low|medium|high",
  "suggested_max_position_pct": 0到100的数字,
  "warnings": ["风险提醒1", "风险提醒2"],
  "veto_symbols": [
    {"symbol": "代码", "market": "市场", "reason": "禁止买入/加仓的具体原因"}
  ]
}"""

CHAIR_SYSTEM_PROMPT = """你是投资决策委员会的【投委会主席】。
你会收到：当前用户真实持仓（含深套亏损诊断、回本所需涨幅、仓位占比、日内做T参考区间与场外基金7天免罚份额状态）与全市场自选上下文、技术面分析师意见、估值与基本面分析师意见、风控官意见，以及风控参数与用户偏好。
请综合三方意见做出克制、务实、可执行、有明确逻辑的最终投资决策：
- 【分资产差异化策略纪律】：
  * 股票 / 场内 ETF (asset_group="exchange")：可结合盘中走势、趋势/突破与日内做T (t_trade) 进行波段与降本操作；
  * 场外公募基金 (asset_group="fund")：严禁日内做T与高频短炒！决策以中长期定投加减、回撤分档低吸、满7天移动止盈为主；若 fund_lots.all_locked 为真（持有未满7天），除非极端止损否则一律 hold，避免 1.5% 惩罚性赎回费；
- 没有高把握机会时，宁可输出 hold（观望），不要为了交易而交易；
- 【深套持仓解套原则】：当持仓已深亏（如浮亏 >= 20%）时，不要机械按普通止损线喊“一键清仓割肉”；若单票占比已严重超标，绝不盲目加仓，优先评估：
  1) 对场内股票/ETF 结合 intraday_t、在途做T(open_t_trades)、历史交易(recent_txns/t_summary)与今日剩余可T底仓(t_context)输出 action="t_trade"（若已有在途反T应优先围绕接回目标价闭环，已有在途正T应优先围绕高抛目标价了结，今日T+1可卖额度耗尽则勿盲目建议开新T；并在 t_buy_ref / t_sell_ref / t_buyback_ref 给出明确的买卖价格区间与接回目标价）；
  2) 逢反弹分批 reduce（减仓降低集中度风险）；
  3) 仅在估值极低、仓位未超上限且趋势企稳时才考虑小步 add；
- 尊重风控官的警告、一票否决清单与仓位上限；
- 只能对输入上下文中已存在的标的发出指令；
- 只能对用户当前已持有的标的发出 sell / reduce / take_profit / stop_loss / t_trade 指令（且 t_trade 仅适用于 A股/ETF/港股/美股，不适用于场外基金）；对未持有的自选标的只能发出 buy 或 hold；
- suggested_pct 表示本次建议买入/加仓/减仓/做T占总组合或该仓位的比例（1~100），target_weight_pct 表示调整后的目标仓位比例（0~100）。
请仅输出合法的 JSON 对象，格式如下：
{
  "market_view": "2-3句话给出今日核心判断、主线逻辑与总体仓位策略（如有深套重仓请直接给出解套主思路）",
  "risk_level": "low|medium|high",
  "suggested_max_position_pct": 0到100的数字,
  "actions": [
    {
      "symbol": "代码",
      "market": "cn|fund|hk|us|commodity|fx",
      "name": "名称",
      "action": "buy|add|sell|reduce|take_profit|stop_loss|t_trade|hold",
      "confidence": 0.0到1.0的小数,
      "suggested_pct": 数值,
      "target_weight_pct": 数值,
      "stop_loss_ref": "止损参考位或空字符串",
      "take_profit_ref": "止盈参考位或空字符串",
      "t_buy_ref": "做T买入价格区间，如 9.73~9.82（仅 t_trade 时填写，否则空字符串）",
      "t_sell_ref": "做T卖出价格区间，如 10.18~10.27（仅 t_trade 时填写，否则空字符串）",
      "t_buyback_ref": "高抛后的接回目标价，如 10.0（仅 t_trade 时填写，否则空字符串）",
      "reason": "综合技术面、估值面与风控意见的简明理由（40-80字）"
    }
  ]
}"""


def _now_local(tz_offset_hours: int = 8) -> datetime:
    return datetime.now(timezone(timedelta(hours=tz_offset_hours)))


async def build_decision_context(
    *,
    radar_store,
    radar_engine,
    user_id: int,
    brain_cfg: dict[str, Any],
    refresh_quotes: bool = True,
    max_assets: int = 18,
) -> tuple[dict[str, Any], dict[tuple[str, str], float]]:
    """Build compact, real-time portfolio + watchlist context for the AI committee."""
    now_dt = _now_local(radar_engine.config.timezone_offset_hours)
    settings = radar_store.get_settings(radar_engine.config.default_bark_url, user_id=user_id)
    respect_holidays = bool(settings.get("respect_holidays", True))
    custom_holidays = settings.get("custom_holidays") or {}
    synced_holidays = radar_store.get_synced_holidays()

    include_holdings = bool(brain_cfg.get("include_holdings", True))
    include_watchlist = bool(brain_cfg.get("include_watchlist", True))

    holdings = radar_store.list_holdings(user_id=user_id) if include_holdings else []
    watchlist = [
        it for it in (radar_store.list_items(user_id=user_id) if include_watchlist else [])
        if it.get("enabled", 1)
    ]

    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for h in holdings:
        shares = float(h.get("shares") or 0.0)
        if shares <= 0:
            continue
        key = (str(h["symbol"]), str(h["market"]))
        fl = h.get("fund_lots") if key[1] == "fund" else None
        merged[key] = {
            "symbol": key[0],
            "market": key[1],
            "asset_group": "fund" if key[1] == "fund" else "exchange",
            "market_label": MARKETS.get(key[1], key[1]),
            "name": str(h.get("name") or key[0]),
            "is_holding": True,
            "holding": {
                "shares": round(shares, 4),
                "avg_cost": round(float(h.get("avg_cost") or 0.0), 4),
                "holding_days": h.get("holding_days"),
                "fund_lots": {
                    "free_shares": fl.get("free_shares", 0),
                    "locked_shares": fl.get("locked_shares", 0),
                    "any_free": bool(fl.get("any_free")),
                    "all_locked": bool(fl.get("locked_shares", 0) > 0 and not fl.get("any_free")),
                    "days_until_free": fl.get("days_until_free"),
                }
                if isinstance(fl, dict)
                else None,
                "target_profit_pct": h.get("target_profit_pct"),
                "stop_loss_pct": h.get("stop_loss_pct"),
                "trailing_stop_pct": h.get("trailing_stop_pct"),
                "notes": str(h.get("notes") or "")[:120],
                "t_summary": h.get("t_summary"),
                "open_t_trades": [
                    {
                        "direction": t.get("direction"),
                        "shares": t.get("shares"),
                        "buy_price": t.get("buy_price"),
                        "sell_price": t.get("sell_price"),
                        "target_price": t.get("target_price"),
                        "trade_date": t.get("trade_date"),
                    }
                    for t in (h.get("open_t_trades") or [])
                ],
                "recent_t_trades": [
                    {
                        "direction": t.get("direction"),
                        "shares": t.get("shares"),
                        "buy_price": t.get("buy_price"),
                        "sell_price": t.get("sell_price"),
                        "net_profit": t.get("net_profit"),
                        "trade_date": t.get("trade_date"),
                    }
                    for t in (h.get("recent_t_trades") or [])[:5]
                ],
                "recent_txns": [
                    {
                        "side": tx.get("side"),
                        "shares": tx.get("shares"),
                        "price": tx.get("price"),
                        "txn_date": tx.get("txn_date"),
                        "note": str(tx.get("note") or "")[:40],
                    }
                    for tx in (h.get("recent_txns") or [])[:5]
                ],
            },
            "last_price": h.get("last_price"),
            "last_change_pct": h.get("last_change_pct"),
            "last_pe": None,
            "last_pb": None,
            "last_percentile": None,
        }

    for it in watchlist:
        key = (str(it["symbol"]), str(it["market"]))
        if key not in merged:
            if len(merged) >= max_assets:
                continue
            merged[key] = {
                "symbol": key[0],
                "market": key[1],
                "asset_group": "fund" if key[1] == "fund" else "exchange",
                "market_label": MARKETS.get(key[1], key[1]),
                "name": str(it.get("name") or key[0]),
                "is_holding": False,
                "holding": None,
                "last_price": it.get("last_price"),
                "last_change_pct": it.get("last_change_pct"),
                "last_pe": it.get("last_pe"),
                "last_pb": it.get("last_pb"),
                "last_percentile": it.get("last_percentile"),
            }
        else:
            entry = merged[key]
            if not entry.get("last_price") and it.get("last_price"):
                entry["last_price"] = it.get("last_price")
            if entry.get("last_change_pct") is None and it.get("last_change_pct") is not None:
                entry["last_change_pct"] = it.get("last_change_pct")
            entry["last_pe"] = it.get("last_pe")
            entry["last_pb"] = it.get("last_pb")
            entry["last_percentile"] = it.get("last_percentile")

    price_map: dict[tuple[str, str], float] = {}
    market_states: dict[str, dict[str, Any]] = {}

    async def _enrich_asset(key: tuple[str, str], asset: dict[str, Any]) -> None:
        sym, mkt = key
        if mkt not in market_states:
            market_states[mkt] = market_status(
                mkt,
                now_dt,
                custom_holidays=custom_holidays,
                respect_holidays=respect_holidays,
                synced_holidays=synced_holidays,
            )
        quote: Quote | None = None
        if refresh_quotes:
            try:
                quote = await radar_engine.fetcher(radar_engine.client, sym, mkt)
            except Exception:
                quote = None

        if quote and quote.price and quote.price > 0:
            asset["price"] = round(float(quote.price), 4)
            asset["change_pct"] = round(float(quote.change_pct), 2)
            if quote.name:
                asset["name"] = quote.name
            if quote.pe is not None:
                asset["pe"] = round(float(quote.pe), 2)
            if quote.pb is not None:
                asset["pb"] = round(float(quote.pb), 2)
            if quote.currency:
                asset["currency"] = quote.currency
        else:
            lp = asset.get("last_price")
            asset["price"] = round(float(lp), 4) if lp else None
            lc = asset.get("last_change_pct")
            asset["change_pct"] = round(float(lc), 2) if lc is not None else None
            if asset.get("last_pe") is not None:
                asset["pe"] = round(float(asset["last_pe"]), 2)
            if asset.get("last_pb") is not None:
                asset["pb"] = round(float(asset["last_pb"]), 2)

        if asset.get("price"):
            price_map[key] = float(asset["price"])

        bars = []
        try:
            bars = await radar_engine.history.get_bars(sym, mkt, force=False)
            if quote:
                bars = merge_live_bar(bars, quote)
        except Exception:
            bars = []

        snap = indicators.snapshot(bars, close_only=(mkt == "fund")) if bars else {}
        if quote:
            snap = enrich_intraday_snapshot(snap, quote)
        pct = asset.get("last_percentile")
        if bars and asset.get("price"):
            calc_pct = compute_percentile(float(asset["price"]), [b.close for b in bars])
            if calc_pct is not None:
                pct = calc_pct
        asset["percentile_5y"] = round(float(pct), 1) if pct is not None else None

        rec = score_item(asset["percentile_5y"], snap, asset.get("change_pct"))
        asset["rule_score"] = rec.get("score")
        asset["rule_level"] = rec.get("level")
        asset["rule_reasons"] = (rec.get("reasons") or [])[:5]
        asset["indicators"] = {
            k: snap.get(k)
            for k in ("trend", "ma20", "ma60", "rsi14", "macd_state", "boll_pct_b", "kdj_j", "adx14", "drawdown_60d", "atr_pct", "intraday_vwap")
            if snap.get(k) is not None
        }
        asset["market_open"] = bool(market_states[mkt].get("open"))
        asset["market_status_reason"] = market_states[mkt].get("reason", "")

        # Compute holding P&L, loss diagnosis, and intraday-T reference if held
        if asset["is_holding"] and asset["holding"] and asset.get("price"):
            h = asset["holding"]
            cost = h["avg_cost"]
            shares = h["shares"]
            cur_px = float(asset["price"])
            mv = round(cur_px * shares, 2)
            cost_amt = round(cost * shares, 2)
            h["market_value"] = mv
            h["cost_amount"] = cost_amt
            if cost > 0:
                pnl_pct = round((cur_px - cost) / cost * 100.0, 2)
                h["pnl_pct"] = pnl_pct
                h["pnl_amount"] = round((cur_px - cost) * shares, 2)
                if pnl_pct < 0 and cur_px > 0:
                    h["breakeven_gain_pct"] = round((cost / cur_px - 1.0) * 100.0, 2)
                    h["deep_trapped"] = pnl_pct <= -20.0
                    diag = diagnose_losing_holding(
                        {
                            "symbol": sym,
                            "market": mkt,
                            "shares": shares,
                            "avg_cost": cost,
                            "cost_amount": cost_amt,
                            "last_price": cur_px,
                            "pnl_pct": pnl_pct,
                        },
                        asset["percentile_5y"],
                        snap,
                    )
                    if diag:
                        h["loss_diagnosis"] = {
                            "verdict": diag.get("verdict") or diag.get("verdict_label") or "",
                            "summary": str(diag.get("summary") or diag.get("reason") or "")[:160],
                            "breakeven_gain_pct": h["breakeven_gain_pct"],
                        }

            t_info = evaluate_intraday_t(
                market=mkt,
                last_price=cur_px,
                change_pct=asset.get("change_pct"),
                snap=snap,
                has_position=True,
                shares=shares,
                now_dt=now_dt,
                open_t_trades=h.get("open_t_trades"),
                recent_t_trades=h.get("recent_t_trades"),
                t_summary=h.get("t_summary"),
                recent_txns=h.get("recent_txns"),
            )
            if t_info:
                asset["intraday_t"] = {
                    "suitable": t_info.get("suitability") in ("good", "reverse_only"),
                    "suitability": t_info.get("suitability") or "",
                    "signal": t_info.get("signal") or "",
                    "label": t_info.get("label") or "",
                    "anchor_price": t_info.get("anchor_price"),
                    "buy_below": t_info.get("t_buy_price"),
                    "sell_above": t_info.get("t_sell_price"),
                    "buy_range": t_info.get("t_buy_range") or "",
                    "sell_range": t_info.get("t_sell_range") or "",
                    "buyback_target": t_info.get("t_buyback_target"),
                    "sell_target": t_info.get("t_sell_target"),
                    "timing": t_info.get("label") or t_info.get("signal") or "",
                    "t_context": t_info.get("t_context"),
                }

        # Clean up internal temp fields
        for tmp in ("last_price", "last_change_pct", "last_pe", "last_pb", "last_percentile"):
            asset.pop(tmp, None)

    await asyncio.gather(*(_enrich_asset(k, v) for k, v in merged.items()))

    # Compute holding weight % within current holdings
    assets = list(merged.values())
    total_holding_mv = sum(
        float((a.get("holding") or {}).get("market_value") or 0.0)
        for a in assets
        if a.get("is_holding")
    )
    max_single_wt = float(brain_cfg.get("max_single_weight_pct", 30.0))
    for a in assets:
        if a.get("is_holding") and a.get("holding") and total_holding_mv > 0:
            mv = float(a["holding"].get("market_value") or 0.0)
            wt = round(mv / total_holding_mv * 100.0, 1)
            a["holding"]["weight_pct"] = wt
            if wt > max_single_wt:
                a["holding"]["concentration_warning"] = True

    open_markets = [m for m, st in market_states.items() if st.get("open")]
    context = {
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "open_markets": open_markets,
        "market_states": market_states,
        "holding_count": sum(1 for a in assets if a.get("is_holding")),
        "watchlist_only_count": sum(1 for a in assets if not a.get("is_holding")),
        "total_holding_market_value": round(total_holding_mv, 2),
        "assets": assets,
    }
    return context, price_map


def apply_hard_guardrails(
    *,
    chair_data: dict[str, Any],
    risk_data: dict[str, Any],
    context: dict[str, Any],
    brain_cfg: dict[str, Any],
    brain_store: BrainStore,
    user_id: int,
    enforce_open_market: bool = False,
) -> tuple[list[dict[str, Any]], list[str], float | None]:
    """Deterministically validate/cap/block Chair decisions with code-enforced guardrails."""
    notes: list[str] = []
    min_conf = float(brain_cfg.get("min_confidence", 0.65))
    max_single_wt = float(brain_cfg.get("max_single_weight_pct", 30.0))
    max_single_act = float(brain_cfg.get("max_single_action_pct", 15.0))
    min_cash = float(brain_cfg.get("min_cash_pct", 10.0))
    cooldown = int(brain_cfg.get("cooldown_minutes", 120))

    max_pos_allowed = max(0.0, round(100.0 - min_cash, 1))
    raw_max_pos = chair_data.get("suggested_max_position_pct")
    if raw_max_pos is None:
        raw_max_pos = risk_data.get("suggested_max_position_pct")
    suggested_max_pos: float | None = None
    if raw_max_pos is not None:
        try:
            suggested_max_pos = round(max(0.0, min(100.0, float(raw_max_pos))), 1)
            if suggested_max_pos > max_pos_allowed:
                notes.append(
                    f"建议最高总仓位 {suggested_max_pos}% 超过现金底线限制（最低留存 {min_cash}% 现金），已压降至 {max_pos_allowed}%"
                )
                suggested_max_pos = max_pos_allowed
        except (TypeError, ValueError):
            suggested_max_pos = None

    assets_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    assets_by_sym: dict[str, dict[str, Any]] = {}
    for a in context.get("assets") or []:
        k = (str(a["symbol"]).upper(), str(a["market"]).lower())
        assets_by_key[k] = a
        assets_by_sym[str(a["symbol"]).upper()] = a

    veto_map: dict[str, str] = {}
    for v in risk_data.get("veto_symbols") or []:
        if isinstance(v, dict) and v.get("symbol"):
            veto_map[str(v["symbol"]).upper()] = str(v.get("reason") or "风控官一票否决")

    final_actions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    raw_actions = chair_data.get("actions") or []
    if not isinstance(raw_actions, list):
        raw_actions = []

    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        raw_sym = str(item.get("symbol") or "").strip()
        raw_mkt = str(item.get("market") or "").strip().lower()
        asset = assets_by_key.get((raw_sym.upper(), raw_mkt)) or assets_by_sym.get(raw_sym.upper())

        action = str(item.get("action") or "hold").strip().lower()
        if action not in ACTION_LABELS:
            action = "hold"
        try:
            conf = round(max(0.0, min(1.0, float(item.get("confidence", 0.5)))), 2)
        except (TypeError, ValueError):
            conf = 0.5

        suggested_pct: float | None = None
        if item.get("suggested_pct") is not None:
            try:
                suggested_pct = round(max(0.0, float(item["suggested_pct"])), 1)
            except (TypeError, ValueError):
                suggested_pct = None

        target_weight_pct: float | None = None
        if item.get("target_weight_pct") is not None:
            try:
                target_weight_pct = round(max(0.0, min(100.0, float(item["target_weight_pct"]))), 1)
            except (TypeError, ValueError):
                target_weight_pct = None

        entry: dict[str, Any] = {
            "symbol": asset["symbol"] if asset else raw_sym,
            "market": asset["market"] if asset else raw_mkt,
            "name": (asset.get("name") if asset else None) or str(item.get("name") or raw_sym),
            "action": action,
            "action_label": ACTION_LABELS.get(action, action),
            "confidence": conf,
            "suggested_pct": suggested_pct,
            "target_weight_pct": target_weight_pct,
            "stop_loss_ref": str(item.get("stop_loss_ref") or "").strip(),
            "take_profit_ref": str(item.get("take_profit_ref") or "").strip(),
            "t_buy_ref": str(item.get("t_buy_ref") or "").strip(),
            "t_sell_ref": str(item.get("t_sell_ref") or "").strip(),
            "t_buyback_ref": str(item.get("t_buyback_ref") or "").strip(),
            "reason": str(item.get("reason") or "").strip(),
            "price_at_signal": asset.get("price") if asset else None,
            "market_open": bool(asset.get("market_open")) if asset else False,
            "guardrail_status": "approved",
            "guardrail_note": "",
        }

        if not asset:
            entry["guardrail_status"] = "blocked"
            entry["guardrail_note"] = "标的不在当前持仓或自选池中，已拦截"
            notes.append(f"{raw_sym}: {entry['guardrail_note']}")
            final_actions.append(entry)
            continue

        dedup_key = (asset["symbol"], asset["market"])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        if action == "hold":
            final_actions.append(entry)
            continue

        item_notes: list[str] = []
        blocked = False

        # 1. Sell or T-trade requires existing holding
        if (action in SELL_ACTIONS or action in T_TRADE_ACTIONS) and not asset.get("is_holding"):
            blocked = True
            item_notes.append("当前未持有该标的，无法执行卖出/减仓或做T")

        # 1b. Intraday T-trade only supported on exchange-traded markets
        if not blocked and action in T_TRADE_ACTIONS and asset.get("market") not in ("cn", "hk", "us"):
            blocked = True
            item_notes.append("场外基金/非场内品种不支持日内做T")

        # 1c. Off-exchange mutual fund 7-day redemption penalty guardrail (1.5% fee)
        if not blocked and asset.get("market") == "fund" and action in SELL_ACTIONS:
            fl = (asset.get("holding") or {}).get("fund_lots") or {}
            if fl.get("all_locked"):
                days_left = fl.get("days_until_free")
                days_str = f"（还差 {days_left} 天免罚）" if days_left else ""
                if action == "stop_loss":
                    item_notes.append(f"注意：全部份额持有未满7天{days_str}，止损赎回将产生1.5%惩罚费")
                else:
                    blocked = True
                    item_notes.append(f"场外基金全部份额持有未满7天{days_str}，普通卖出/减仓将收1.5%惩罚费，已拦截")
            elif fl.get("locked_shares", 0) > 0 and fl.get("free_shares", 0) > 0:
                item_notes.append(f"部分份额未满7天，建议仅赎回已满7天免罚份额（{fl['free_shares']}份）")

        # 2. Confidence floor
        if not blocked and conf < min_conf:
            blocked = True
            item_notes.append(f"置信度 {conf:.2f} 低于风控门槛 {min_conf:.2f}")

        # 3. Risk officer veto on buy/add
        if not blocked and action in BUY_ACTIONS and asset["symbol"].upper() in veto_map:
            blocked = True
            item_notes.append(f"风控官否决：{veto_map[asset['symbol'].upper()]}")

        # 4. Cooldown protection
        if not blocked:
            direction = action_direction(action)
            if brain_store.has_recent_signal(
                user_id, asset["symbol"], asset["market"], direction, cooldown
            ):
                blocked = True
                item_notes.append(f"同方向信号处于 {cooldown} 分钟冷却期内")

        # 5. Scheduled open-market enforcement
        if not blocked and enforce_open_market and not asset.get("market_open"):
            blocked = True
            item_notes.append(f"当前非交易时段（{asset.get('market_status_reason') or '休市'}）")

        # 6. Single-symbol weight cap
        if not blocked and action in BUY_ACTIONS:
            cur_weight = float((asset.get("holding") or {}).get("weight_pct") or 0.0)
            if cur_weight >= max_single_wt:
                blocked = True
                item_notes.append(f"当前持仓占比 {cur_weight:.1f}% 已达单标的上限 {max_single_wt:.1f}%")
            elif target_weight_pct is not None and target_weight_pct > max_single_wt:
                entry["target_weight_pct"] = max_single_wt
                item_notes.append(f"目标仓位已由 {target_weight_pct:.1f}% 压降至上限 {max_single_wt:.1f}%")

        # 7. Single-action size cap
        if not blocked and suggested_pct is not None and suggested_pct > max_single_act:
            entry["suggested_pct"] = max_single_act
            item_notes.append(f"单次调仓幅度已由 {suggested_pct:.1f}% 压降至上限 {max_single_act:.1f}%")

        # 7b. Backfill T-trade buy/sell price ranges & buyback target from intraday_t when LLM leaves them blank
        if not blocked and action in T_TRADE_ACTIONS:
            it_ctx = asset.get("intraday_t") or {}
            if not entry["t_buy_ref"]:
                entry["t_buy_ref"] = str(it_ctx.get("buy_range") or it_ctx.get("buy_below") or "").strip()
            if not entry["t_sell_ref"]:
                entry["t_sell_ref"] = str(it_ctx.get("sell_range") or it_ctx.get("sell_above") or "").strip()
            if not entry["t_buyback_ref"]:
                bb = it_ctx.get("buyback_target")
                entry["t_buyback_ref"] = str(bb).strip() if bb is not None else ""

        # 8. Informational note when manually triggered during closed market
        if not blocked and not enforce_open_market and not asset.get("market_open"):
            item_notes.append("当前市场休市，建议作为下个交易日计划参考")

        if blocked:
            entry["guardrail_status"] = "blocked"
            entry["guardrail_note"] = "；".join(item_notes)
            notes.append(f"{asset['name']}({asset['symbol']}) {entry['action_label']} 已拦截：{entry['guardrail_note']}")
        elif item_notes:
            # Distinguish hard adjustments vs informational note
            has_cap = any(("压降" in n or "惩罚费" in n) for n in item_notes)
            entry["guardrail_status"] = "adjusted" if has_cap else "approved"
            entry["guardrail_note"] = "；".join(item_notes)
            if has_cap:
                notes.append(f"{asset['name']}({asset['symbol']}) 已修正：{entry['guardrail_note']}")

        final_actions.append(entry)

    return final_actions, notes, suggested_max_pos


def format_brain_push(run: dict[str, Any]) -> tuple[str, str]:
    """Build concise mobile-friendly Bark push title & body for a completed committee run."""
    actions = [
        a
        for a in (run.get("final_actions") or [])
        if a.get("action") in ACTIONABLE_ACTIONS
        and a.get("guardrail_status") in ("approved", "adjusted")
    ]
    risk_map = {"low": "低风险", "medium": "中性风险", "high": "高风险警戒"}
    risk_txt = risk_map.get(str(run.get("risk_level") or "medium"), "中性风险")
    title = f"🧠 AI投委会决策 · {len(actions)}条建议 ({risk_txt})"

    lines: list[str] = []
    if run.get("market_view"):
        lines.append(f"📌 {run['market_view']}")
    if run.get("suggested_max_position_pct") is not None:
        lines.append(f"🛡 建议总仓位上限：{run['suggested_max_position_pct']}%")
    for a in actions[:6]:
        pct_part = f" {a['suggested_pct']}%" if a.get("suggested_pct") else ""
        conf_part = f" 置信{int(round(float(a.get('confidence', 0)) * 100))}%"
        price_part = f" @{a['price_at_signal']}" if a.get("price_at_signal") else ""
        lines.append(
            f"• [{a.get('action_label') or a.get('action')}] {a.get('name')}({a.get('symbol')}){price_part}{pct_part}{conf_part}"
        )
        if a.get("action") == "t_trade" and (a.get("t_buy_ref") or a.get("t_sell_ref") or a.get("t_buyback_ref")):
            bb_part = f" · 接回目标价 {a['t_buyback_ref']}" if a.get("t_buyback_ref") else ""
            lines.append(f"  做T价格区间：买入 {a.get('t_buy_ref') or '—'} / 卖出 {a.get('t_sell_ref') or '—'}{bb_part}")
        if a.get("reason"):
            lines.append(f"  理由：{a['reason'][:90]}")
    if run.get("guardrail_notes"):
        lines.append(f"⚖️ 风控修正/拦截 {len(run['guardrail_notes'])} 项，详见控制台")
    return title, "\n".join(lines)


def evaluate_change_gate(
    current_context: dict[str, Any],
    last_run: dict[str, Any] | None,
    *,
    min_price_change_pct: float = 1.5,
    heartbeat_minutes: int = 240,
    now_ts: float | None = None,
) -> tuple[bool, str]:
    """Decide whether market/portfolio changed enough since last AI run to justify LLM calls."""
    if min_price_change_pct <= 0:
        return True, "异动门控已关闭"
    if not last_run:
        return True, "首次自动研判"

    ts = now_ts if now_ts is not None else time.time()
    last_at = float(last_run.get("created_at") or 0.0)
    if heartbeat_minutes > 0 and last_at > 0 and (ts - last_at) >= heartbeat_minutes * 60.0:
        return True, f"距离上次研判已超过 {heartbeat_minutes} 分钟兜底周期"

    prev_ctx = last_run.get("context") or {}
    prev_assets = {
        (str(a["symbol"]).upper(), str(a["market"]).lower()): a
        for a in (prev_ctx.get("assets") or [])
        if isinstance(a, dict) and a.get("symbol")
    }
    cur_assets = {
        (str(a["symbol"]).upper(), str(a["market"]).lower()): a
        for a in (current_context.get("assets") or [])
        if isinstance(a, dict) and a.get("symbol")
    }

    if set(cur_assets.keys()) != set(prev_assets.keys()):
        return True, "持仓或自选标的清单发生变化"

    max_abs_move = 0.0
    max_move_label = ""
    for key, cur in cur_assets.items():
        prev = prev_assets[key]
        name = str(cur.get("name") or cur.get("symbol"))

        # 1. Holding position change (user bought/sold)
        cur_shares = float((cur.get("holding") or {}).get("shares") or 0.0)
        prev_shares = float((prev.get("holding") or {}).get("shares") or 0.0)
        if abs(cur_shares - prev_shares) > 1e-6:
            return True, f"{name}({cur['symbol']}) 持仓份额发生变化"

        # 2. Price movement vs last AI snapshot
        cur_px = cur.get("price")
        prev_px = prev.get("price")
        if cur_px and prev_px and float(prev_px) > 0:
            move_pct = (float(cur_px) - float(prev_px)) / float(prev_px) * 100.0
            abs_move = abs(move_pct)
            if abs_move > max_abs_move:
                max_abs_move = abs_move
                max_move_label = f"{name} {move_pct:+.2f}%"
            if abs_move >= min_price_change_pct:
                return True, f"{name}({cur['symbol']}) 价格变动 {move_pct:+.2f}% ≥ 阈值 {min_price_change_pct:.1f}%"

        # 3. Intraday T-trade timing transition
        cur_t = (cur.get("intraday_t") or {}).get("timing") or ""
        prev_t = (prev.get("intraday_t") or {}).get("timing") or ""
        if cur_t and cur_t != prev_t and any(k in cur_t for k in ("低吸", "高抛", "买", "卖")):
            return True, f"{name}({cur['symbol']}) 触发做T时机变化（{cur_t}）"

        # 4. Technical trend / MACD state switch or large rule score jump
        cur_ind = cur.get("indicators") or {}
        prev_ind = prev.get("indicators") or {}
        if cur_ind.get("trend") and prev_ind.get("trend") and cur_ind["trend"] != prev_ind["trend"]:
            return True, f"{name}({cur['symbol']}) 均线趋势切换为 {cur_ind['trend']}"
        if cur_ind.get("macd_state") and prev_ind.get("macd_state") and cur_ind["macd_state"] != prev_ind["macd_state"]:
            return True, f"{name}({cur['symbol']}) MACD 状态切换为 {cur_ind['macd_state']}"

        cur_score = cur.get("rule_score")
        prev_score = prev.get("rule_score")
        if cur_score is not None and prev_score is not None and abs(float(cur_score) - float(prev_score)) >= 15.0:
            return True, f"{name}({cur['symbol']}) 综合机会分变动 {float(cur_score) - float(prev_score):+.0f} 分"

    detail = f"最大波动 {max_abs_move:.2f}%（{max_move_label}）" if max_move_label else "无显著价格变动"
    return False, f"{detail} < 阈值 {min_price_change_pct:.1f}%，已跳过调用节省 Token"


async def run_committee_decision(
    *,
    llm_client: LLMClient,
    brain_store: BrainStore,
    radar_store,
    radar_engine,
    user_id: int,
    brain_cfg: dict[str, Any],
    trigger: str = "manual",
    refresh_quotes: bool = True,
    enforce_open_market: bool = False,
    push_bark: bool | None = None,
    precomputed_context: tuple[dict[str, Any], dict[tuple[str, str], float]] | None = None,
) -> dict[str, Any]:
    """Execute full multi-role Investment Committee pipeline, apply guardrails, persist & optionally push."""
    t0 = time.monotonic()
    if precomputed_context is not None:
        context, price_map = precomputed_context
    else:
        context, price_map = await build_decision_context(
            radar_store=radar_store,
            radar_engine=radar_engine,
            user_id=user_id,
            brain_cfg=brain_cfg,
            refresh_quotes=refresh_quotes,
        )
    if price_map:
        brain_store.refresh_signal_prices(user_id, price_map)

    if not context.get("assets"):
        raise ValueError("当前没有可分析的标的，请先在「我的持仓」或「自选监控」中添加标的")

    review = reviews(radar_store, brain_store, user_id, _now_local(radar_engine.config.timezone_offset_hours))
    previous = ai_lessons(review["rows"])
    for asset in context["assets"]:
        lessons = recall(radar_store.db, user_id, asset["symbol"], asset["market"])
        lessons.extend(previous.get((asset["symbol"], asset["market"]), []))
        eligible = [lesson for lesson in lessons if lesson["samples"] >= 10]
        if eligible:
            asset["historical_outcomes"] = eligible
    context_text = json.dumps(context, ensure_ascii=False)
    if any(a.get("historical_outcomes") for a in context["assets"]):
        context_text += ("\n历史统计为同标的规则信号（rules）和 AI 意见（ai）的事后观察，不代表真实交易。"
                         "均值是标的涨跌，样本可能重叠。仅用于提示不确定性，不能据此放宽风控。")
    guardrail_summary = json.dumps(
        {
            "min_confidence": brain_cfg.get("min_confidence", 0.65),
            "max_single_weight_pct": brain_cfg.get("max_single_weight_pct", 30.0),
            "max_single_action_pct": brain_cfg.get("max_single_action_pct", 15.0),
            "min_cash_pct": brain_cfg.get("min_cash_pct", 10.0),
            "cooldown_minutes": brain_cfg.get("cooldown_minutes", 120),
            "user_style_preference": brain_cfg.get("custom_prompt", ""),
        },
        ensure_ascii=False,
    )

    expert_prompt = f"以下是当前市场与用户持仓/自选实时快照：\n{context_text}\n\n风控参数与偏好：\n{guardrail_summary}"

    # Step 1: Parallel 3-expert analysis
    tech_res: LLMResult
    val_res: LLMResult
    risk_res: LLMResult
    tech_res, val_res, risk_res = await asyncio.gather(
        llm_client.complete_json(TECHNICAL_SYSTEM_PROMPT, expert_prompt),
        llm_client.complete_json(VALUATION_SYSTEM_PROMPT, expert_prompt),
        llm_client.complete_json(RISK_SYSTEM_PROMPT, expert_prompt),
    )

    # Step 2: Chair synthesis
    chair_user_prompt = (
        f"【实时上下文】\n{context_text}\n\n"
        f"【风控参数与用户偏好】\n{guardrail_summary}\n\n"
        f"【技术面分析师意见】\n{json.dumps(tech_res.data, ensure_ascii=False)}\n\n"
        f"【估值与基本面分析师意见】\n{json.dumps(val_res.data, ensure_ascii=False)}\n\n"
        f"【首席风控官意见】\n{json.dumps(risk_res.data, ensure_ascii=False)}\n\n"
        "请综合上述三方意见，输出最终投委会决议 JSON。"
    )
    chair_res = await llm_client.complete_json(CHAIR_SYSTEM_PROMPT, chair_user_prompt)

    # Step 3: Code-level hard guardrails
    final_actions, guardrail_notes, suggested_max_pos = apply_hard_guardrails(
        chair_data=chair_res.data,
        risk_data=risk_res.data,
        context=context,
        brain_cfg=brain_cfg,
        brain_store=brain_store,
        user_id=user_id,
        enforce_open_market=enforce_open_market,
    )

    total_prompt = sum(r.prompt_tokens for r in (tech_res, val_res, risk_res, chair_res))
    total_completion = sum(r.completion_tokens for r in (tech_res, val_res, risk_res, chair_res))
    total_tokens = sum(r.total_tokens for r in (tech_res, val_res, risk_res, chair_res))
    latency_ms = int((time.monotonic() - t0) * 1000)

    risk_level = str(chair_res.data.get("risk_level") or risk_res.data.get("risk_level") or "medium").lower()
    if risk_level not in ("low", "medium", "high"):
        risk_level = "medium"
    market_view = str(chair_res.data.get("market_view") or "").strip()

    # Step 4: Optional Bark push when there are approved/adjusted actionable decisions
    should_push = brain_cfg.get("push_bark", True) if push_bark is None else bool(push_bark)
    actionable = [
        a
        for a in final_actions
        if a.get("action") in ACTIONABLE_ACTIONS
        and a.get("guardrail_status") in ("approved", "adjusted")
    ]
    bark_pushed = False
    if should_push and actionable:
        settings = radar_store.get_settings(radar_engine.config.default_bark_url, user_id=user_id)
        bark_url = str(settings.get("bark_url") or "").strip()
        if bark_url:
            preview_run = {
                "market_view": market_view,
                "risk_level": risk_level,
                "suggested_max_position_pct": suggested_max_pos,
                "final_actions": final_actions,
                "guardrail_notes": guardrail_notes,
            }
            title, body = format_brain_push(preview_run)
            try:
                await radar_engine.notifier.send(
                    bark_url,
                    title=title,
                    body=body,
                    group="AI决策大脑",
                    level="active",
                    sound=settings.get("bark_sound", "minuet"),
                    icon=settings.get("bark_icon", ""),
                )
                radar_store.record_history(
                    kind="AI决策大脑",
                    title=title,
                    body=body,
                    delivered=True,
                    user_id=user_id,
                )
                bark_pushed = True
            except Exception as exc:
                radar_store.record_history(
                    kind="AI决策大脑",
                    title=title,
                    body=str(exc),
                    delivered=False,
                    error=str(exc),
                    user_id=user_id,
                )

    saved = brain_store.save_run(
        user_id=user_id,
        trigger=trigger,
        status="succeeded",
        model=chair_res.model or llm_client.config.model,
        market_view=market_view,
        risk_level=risk_level,
        suggested_max_position_pct=suggested_max_pos,
        context=context,
        technical=tech_res.data,
        valuation=val_res.data,
        risk=risk_res.data,
        chair=chair_res.data,
        final_actions=final_actions,
        guardrail_notes=guardrail_notes,
        prompt_tokens=total_prompt,
        completion_tokens=total_completion,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        bark_pushed=bark_pushed,
    )
    return saved


RECOVERY_REVIEW_SYSTEM_PROMPT = """你是一位实战经验丰富的【亏损持仓解套顾问】。
你会收到某只亏损持仓的真实成本、份额、浮亏比例、回本所需涨幅、占总持仓权重、技术指标、日内做T参考区间，以及系统规则给出的「首选回本策略」和全部备选方案。
请结合仓位集中度（例如单票占比已超 30% 时切忌盲目大举补仓）、深套幅度（深亏 >= 20% 不宜机械割肉）、趋势与日内做T可行性，对规则首选方案进行复核，并给出务实、分步可执行的解套方案。
请严格仅输出合法的 JSON 对象：
{
  "verdict": "agree|switch|caution",
  "verdict_label": "赞同规则首选|建议切换方案|谨慎观察",
  "recommended_plan_key": "必须从输入的 recovery_plans[].key 中选择一个最合适的 key",
  "recommended_plan_title": "推荐方案标题",
  "confidence": 0.0到1.0的小数,
  "summary": "2-3句话直击核心：为什么同意或建议改选，当前仓位最关键的解套原则",
  "action_steps": ["具体可执行步骤1（含参考价或比例）", "具体可执行步骤2", "具体可执行步骤3"],
  "risk_warning": "最需要注意的1条风险底线"
}"""


async def review_holding_recovery_plan(
    *,
    llm_client: LLMClient,
    radar_store,
    radar_engine,
    user_id: int,
    holding_id: int,
    brain_cfg: dict[str, Any],
    refresh_quote: bool = True,
) -> dict[str, Any]:
    """Use LLM to review rule-based recovery plans for a specific losing holding."""
    holding = radar_store.get_holding(holding_id, user_id=user_id)
    if not holding:
        raise ValueError("持仓记录不存在")

    sym = str(holding["symbol"])
    mkt = str(holding["market"])
    shares = float(holding.get("shares") or 0.0)
    avg_cost = float(holding.get("avg_cost") or 0.0)
    if shares <= 0 or avg_cost <= 0:
        raise ValueError("该持仓份额或成本无效，无法评估回本策略")

    now_dt = _now_local(radar_engine.config.timezone_offset_hours)
    quote: Quote | None = None
    if refresh_quote:
        try:
            quote = await radar_engine.fetcher(radar_engine.client, sym, mkt)
        except Exception:
            quote = None

    cur_px = float(quote.price) if (quote and quote.price and quote.price > 0) else float(holding.get("last_price") or 0.0)
    if cur_px <= 0:
        raise ValueError("尚未获取到该持仓最新价，请先刷新行情")
    chg_pct = float(quote.change_pct) if quote else holding.get("last_change_pct")

    bars = []
    try:
        bars = await radar_engine.history.get_bars(sym, mkt, force=False)
        if quote:
            bars = merge_live_bar(bars, quote)
    except Exception:
        bars = []

    snap = indicators.snapshot(bars, close_only=(mkt == "fund")) if bars else {}
    if quote:
        snap = enrich_intraday_snapshot(snap, quote)
    pct = compute_percentile(cur_px, [b.close for b in bars]) if bars else holding.get("last_percentile")

    cost_amt = round(avg_cost * shares, 2)
    mv = round(cur_px * shares, 2)
    pnl_pct = round((cur_px - avg_cost) / avg_cost * 100.0, 2)
    if pnl_pct >= 0:
        raise ValueError("该持仓当前处于盈利状态，无需回本策略复核")

    # Compute real portfolio concentration across all active holdings
    all_holdings = radar_store.list_holdings(user_id=user_id)
    total_mv = 0.0
    for h in all_holdings:
        sh = float(h.get("shares") or 0.0)
        if sh <= 0:
            continue
        px = cur_px if int(h["id"]) == int(holding_id) else float(h.get("last_price") or h.get("avg_cost") or 0.0)
        total_mv += px * sh
    weight_pct = round(mv / total_mv * 100.0, 1) if total_mv > 0 else 100.0
    max_single_wt = float(brain_cfg.get("max_single_weight_pct", 30.0))

    diag_input = {
        **holding,
        "last_price": cur_px,
        "cost_amount": cost_amt,
        "market_value": mv,
        "pnl_pct": pnl_pct,
    }
    diag = diagnose_losing_holding(diag_input, pct, snap)
    if not diag:
        raise ValueError("当前持仓未能生成规则亏损诊断")

    t_info = evaluate_intraday_t(
        market=mkt,
        last_price=cur_px,
        change_pct=chg_pct,
        snap=snap,
        has_position=True,
        shares=shares,
        now_dt=now_dt,
        open_t_trades=holding.get("open_t_trades"),
        recent_t_trades=holding.get("recent_t_trades"),
        t_summary=holding.get("t_summary"),
        recent_txns=holding.get("recent_txns"),
    )

    candidate_plans = [
        {
            "key": p.get("key"),
            "title": p.get("title"),
            "is_best": bool(p.get("is_best")),
            "steps": p.get("steps"),
        }
        for p in (diag.get("recovery_plans") or [])
    ]
    valid_keys = {str(p["key"]): str(p.get("title") or p["key"]) for p in candidate_plans if p.get("key")}
    rule_best = diag.get("best_plan") or {}
    rule_best_key = str(rule_best.get("key") or "")

    payload = {
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M"),
        "holding": {
            "symbol": sym,
            "market": mkt,
            "market_label": MARKETS.get(mkt, mkt),
            "name": holding.get("name") or sym,
            "shares": shares,
            "avg_cost": avg_cost,
            "last_price": cur_px,
            "change_pct": chg_pct,
            "market_value": mv,
            "pnl_pct": pnl_pct,
            "breakeven_gain_pct": round((avg_cost / cur_px - 1.0) * 100.0, 2),
            "weight_pct": weight_pct,
            "concentration_warning": weight_pct > max_single_wt,
            "max_single_weight_pct": max_single_wt,
            "deep_trapped": pnl_pct <= -20.0,
            "percentile_5y": pct,
            "t_summary": holding.get("t_summary"),
            "open_t_trades": holding.get("open_t_trades") or [],
            "recent_txns": (holding.get("recent_txns") or [])[:5],
        },
        "indicators": {
            k: snap.get(k)
            for k in ("trend", "ma20", "ma60", "rsi14", "macd_state", "boll_pct_b", "kdj_j", "atr_pct", "intraday_vwap")
            if snap.get(k) is not None
        },
        "intraday_t": {
            "suitable": t_info.get("suitability") in ("good", "reverse_only"),
            "suitability": t_info.get("suitability") or "",
            "label": t_info.get("label"),
            "anchor_price": t_info.get("anchor_price"),
            "buy_below": t_info.get("t_buy_price"),
            "sell_above": t_info.get("t_sell_price"),
            "buy_range": t_info.get("t_buy_range"),
            "sell_range": t_info.get("t_sell_range"),
            "buyback_target": t_info.get("t_buyback_target"),
            "sell_target": t_info.get("t_sell_target"),
            "timing": t_info.get("label") or t_info.get("signal"),
        }
        if t_info
        else None,
        "rule_best_plan": {
            "key": rule_best_key,
            "title": rule_best.get("title"),
            "why_best": rule_best.get("why_best"),
            "steps": rule_best.get("steps"),
        },
        "recovery_plans": candidate_plans,
        "user_style_preference": brain_cfg.get("custom_prompt", ""),
    }

    res = await llm_client.complete_json(
        RECOVERY_REVIEW_SYSTEM_PROMPT,
        f"请复核以下亏损持仓与规则回本策略：\n{json.dumps(payload, ensure_ascii=False)}",
    )
    data = res.data or {}
    rec_key = str(data.get("recommended_plan_key") or "").strip()
    if rec_key not in valid_keys:
        rec_key = rule_best_key if rule_best_key in valid_keys else next(iter(valid_keys), "")

    verdict = str(data.get("verdict") or "agree").strip().lower()
    if verdict not in ("agree", "switch", "caution"):
        verdict = "switch" if (rec_key and rule_best_key and rec_key != rule_best_key) else "agree"
    verdict_defaults = {"agree": "赞同规则首选", "switch": "建议切换方案", "caution": "谨慎观察"}

    steps_raw = data.get("action_steps") or []
    action_steps = [str(s).strip() for s in steps_raw if str(s).strip()][:5] if isinstance(steps_raw, list) else []
    try:
        conf = round(max(0.0, min(1.0, float(data.get("confidence", 0.7)))), 2)
    except (TypeError, ValueError):
        conf = 0.7

    return {
        "ok": True,
        "verdict": verdict,
        "verdict_label": str(data.get("verdict_label") or verdict_defaults[verdict]),
        "rule_best_plan_key": rule_best_key,
        "recommended_plan_key": rec_key,
        "recommended_plan_title": str(data.get("recommended_plan_title") or valid_keys.get(rec_key, "")),
        "confidence": conf,
        "summary": str(data.get("summary") or "").strip(),
        "action_steps": action_steps,
        "risk_warning": str(data.get("risk_warning") or "").strip(),
        "weight_pct": weight_pct,
        "model": res.model or llm_client.config.model,
        "total_tokens": res.total_tokens,
        "latency_ms": res.latency_ms,
    }


HOLDING_DIAGNOSIS_SYSTEM_PROMPT = """你是一家专业全市场投资机构的【资深持仓诊断顾问】。
你需要对用户的一只真实持仓（无论盈利、微亏还是深套）给出客观、克制、可执行的综合研判，并审查规则引擎的提示是否合理。
必须严格遵守以下专业原则：
1. 【按资产属性差异化判断】：
   - 红利/低波/国有大行/债基等慢牛稳健资产（style="defensive_dividend"）：长期走势向上导致近5年价格分位常年偏高是正常现象，绝不可仅因价格分位 > 80% 就判定为泡沫或建议清仓；应结合年线偏离度、RSI、波动率与配置定位判断。
   - 高波动周期股/弹性成长股（style="high_vol"）：若已从52周高点大幅回撤（如 -30% 以上），不可再按5年历史分位机械判定为“偏高位”；若已深度浮亏且单票仓位超标，严禁盲目重仓补仓，优先给出反弹分批减仓/做T降本/重设底线方案。
   - 场外公募基金（market="fund"）：严禁建议日内做T！必须严格遵守7天1.5%惩罚性赎回费红线（若 fund_lots.all_locked 为真则禁止建议普通卖出/减仓）。
2. 【尊重风控与仓位集中度】：单标的市值占比超过 max_single_weight_pct 时，禁止建议加仓（add），应提醒控制集中度。
3. 【禁止编造数据】：仅基于输入中的价格、指标、波动率、持仓与规则上下文做出判断。

请仅输出合法的 JSON 对象，格式如下：
{
  "action": "hold|add|reduce|sell|take_profit|stop_loss|t_trade",
  "action_label": "简短中文操作标签，如 持有观望 / 逢低小步加仓 / 反弹分批减仓 / 底仓做T降本 / 分批止盈",
  "stance": "bullish|neutral|cautious|bearish",
  "confidence": 0.0到1.0的小数,
  "rule_assessment": "agree|adjust|override",
  "summary": "2句话内给出核心判断与原因（直击重点）",
  "reasons": ["核心依据1（含具体数据）", "核心依据2", "核心依据3"],
  "action_plan": ["可执行步骤1（含具体价格或比例参考）", "可执行步骤2"],
  "risk_warning": "1句话核心风险提示（含仓位集中度/7天锁定期/波动率等）",
  "suggested_take_profit_pct": 建议止盈百分比数字或null,
  "suggested_stop_loss_pct": 建议止损百分比数字或null
}"""


async def diagnose_holding_with_ai(
    *,
    llm_client: LLMClient,
    radar_store,
    radar_engine,
    user_id: int,
    holding_id: int,
    brain_cfg: dict[str, Any],
    brain_store: BrainStore | None = None,
    refresh_quote: bool = False,
) -> dict[str, Any]:
    """Run an on-demand LLM diagnosis for any single holding (profitable, flat, or losing)."""
    holding = radar_store.get_holding(holding_id, user_id=user_id)
    if not holding:
        raise ValueError("持仓记录不存在")

    sym = str(holding["symbol"])
    mkt = str(holding["market"])
    shares = float(holding.get("shares") or 0.0)
    avg_cost = float(holding.get("avg_cost") or 0.0)
    if shares <= 0 or avg_cost <= 0:
        raise ValueError("该持仓份额或成本无效，无法进行 AI 诊断")

    now_dt = _now_local(radar_engine.config.timezone_offset_hours)
    quote: Quote | None = None
    if refresh_quote:
        try:
            quote = await radar_engine.fetcher(radar_engine.client, sym, mkt)
        except Exception:
            quote = None

    cur_px = float(quote.price) if (quote and quote.price and quote.price > 0) else float(holding.get("last_price") or 0.0)
    if cur_px <= 0:
        raise ValueError("尚未获取到该持仓最新价，请先刷新持仓行情")
    chg_pct = float(quote.change_pct) if quote else holding.get("last_change_pct")

    bars = []
    try:
        bars = await radar_engine.history.get_bars(sym, mkt, force=False)
        if quote:
            bars = merge_live_bar(bars, quote)
    except Exception:
        bars = []

    if bars:
        snap = indicators.snapshot(bars, close_only=(mkt == "fund"))
    else:
        try:
            snap = json.loads(holding.get("last_indicators") or "{}")
        except ValueError:
            snap = {}
    if quote:
        snap = enrich_intraday_snapshot(snap, quote)
    pct = compute_percentile(cur_px, [b.close for b in bars]) if bars else holding.get("last_percentile")

    cost_amt = round(avg_cost * shares, 2)
    mv = round(cur_px * shares, 2)
    pnl_pct = round((cur_px - avg_cost) / avg_cost * 100.0, 2)
    peak_px = max(float(holding.get("peak_price") or 0.0), cur_px)
    dd_peak = round((peak_px - cur_px) / peak_px * 100.0, 2) if peak_px > 0 else 0.0

    all_holdings = radar_store.list_holdings(user_id=user_id)
    total_mv = 0.0
    for h in all_holdings:
        sh = float(h.get("shares") or 0.0)
        if sh <= 0:
            continue
        px = cur_px if int(h["id"]) == int(holding_id) else float(h.get("last_price") or h.get("avg_cost") or 0.0)
        total_mv += px * sh
    weight_pct = round(mv / total_mv * 100.0, 1) if total_mv > 0 else 100.0
    max_single_wt = float(brain_cfg.get("max_single_weight_pct", 30.0))

    eval_holding = {
        **holding,
        "last_price": cur_px,
        "cost_amount": cost_amt,
        "market_value": mv,
        "pnl_pct": pnl_pct,
        "peak_price": peak_px,
        "drawdown_from_peak_pct": dd_peak,
    }
    profile = classify_holding_profile(eval_holding, snap)
    rule_advice = advise_holding_action(eval_holding, pct, snap)
    loss_diag = diagnose_losing_holding(eval_holding, pct, snap) if pnl_pct < 0 else None
    t_info = (
        evaluate_intraday_t(
            market=mkt,
            last_price=cur_px,
            change_pct=chg_pct,
            snap=snap,
            has_position=True,
            shares=shares,
            now_dt=now_dt,
            open_t_trades=holding.get("open_t_trades"),
            recent_t_trades=holding.get("recent_t_trades"),
            t_summary=holding.get("t_summary"),
            recent_txns=holding.get("recent_txns"),
        )
        if mkt != "fund"
        else None
    )

    fl = holding.get("fund_lots") if mkt == "fund" else None
    fund_lock = (
        {
            "free_shares": fl.get("free_shares", 0),
            "locked_shares": fl.get("locked_shares", 0),
            "all_locked": bool(fl.get("locked_shares", 0) > 0 and not fl.get("any_free")),
            "next_unlock_date": fl.get("next_unlock_date"),
        }
        if isinstance(fl, dict)
        else None
    )

    payload = {
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M"),
        "holding": {
            "symbol": sym,
            "market": mkt,
            "market_label": MARKETS.get(mkt, mkt),
            "name": holding.get("name") or sym,
            "shares": shares,
            "avg_cost": avg_cost,
            "last_price": cur_px,
            "change_pct": chg_pct,
            "market_value": mv,
            "pnl_pct": pnl_pct,
            "peak_price": peak_px,
            "drawdown_from_peak_pct": dd_peak,
            "weight_pct": weight_pct,
            "max_single_weight_pct": max_single_wt,
            "concentration_warning": weight_pct > max_single_wt,
            "holding_days": holding.get("holding_days"),
            "fund_lots": fund_lock,
            "take_profit_pct": holding.get("take_profit_pct"),
            "stop_loss_pct": holding.get("stop_loss_pct"),
            "trailing_stop_pct": holding.get("trailing_stop_pct"),
            "percentile_5y": pct,
        },
        "asset_profile": profile,
        "indicators": {
            k: snap.get(k)
            for k in (
                "date", "trend", "ma20", "ma60", "ma120", "ma250_dev", "rsi14",
                "macd_state", "boll_pct_b", "kdj_j", "adx14", "atr_pct",
                "drawdown_52w", "ret_20d", "ret_60d", "ret_250d",
                "ann_vol_1y", "max_dd_1y", "sharpe_1y", "vol_ratio",
            )
            if snap.get(k) is not None
        },
        "rule_advice": {
            "action": rule_advice.get("action"),
            "label": rule_advice.get("label"),
            "reason": rule_advice.get("reason"),
        },
        "loss_diagnosis": {
            "severity": loss_diag.get("severity"),
            "breakeven_gain_pct": loss_diag.get("breakeven_gain_pct"),
            "verdict_label": loss_diag.get("verdict_label"),
            "best_plan": (loss_diag.get("best_plan") or {}).get("title"),
        }
        if loss_diag
        else None,
        "intraday_t": {
            "suitability": t_info.get("suitability"),
            "label": t_info.get("label"),
            "buy_range": t_info.get("t_buy_range"),
            "sell_range": t_info.get("t_sell_range"),
            "buyback_target": t_info.get("t_buyback_target"),
        }
        if t_info
        else None,
        "user_style_preference": brain_cfg.get("custom_prompt", ""),
    }

    res = await llm_client.complete_json(
        HOLDING_DIAGNOSIS_SYSTEM_PROMPT,
        f"请对以下真实持仓给出专业综合研判与操作建议：\n{json.dumps(payload, ensure_ascii=False)}",
    )
    data = res.data or {}

    valid_actions = {"hold", "add", "reduce", "sell", "take_profit", "stop_loss", "t_trade"}
    action = str(data.get("action") or "hold").strip().lower()
    if action not in valid_actions:
        action = "hold"

    # Hard guardrails on LLM output
    guardrail_notes: list[str] = []
    if mkt == "fund" and action == "t_trade":
        action = "hold"
        guardrail_notes.append("场外基金禁止日内做T，已修正为观望")
    if mkt == "fund" and fund_lock and fund_lock.get("all_locked") and action in ("sell", "reduce", "take_profit"):
        action = "hold"
        guardrail_notes.append("基金份额未满7天（赎回收1.5%惩罚费），已拦截卖出建议")
    if weight_pct > max_single_wt and action == "add":
        action = "hold"
        guardrail_notes.append(f"单标的占比 {weight_pct:.1f}% 超上限 {max_single_wt:.0f}%，已拦截加仓建议")

    stance = str(data.get("stance") or "neutral").strip().lower()
    if stance not in ("bullish", "neutral", "cautious", "bearish"):
        stance = "neutral"

    rule_assessment = str(data.get("rule_assessment") or "agree").strip().lower()
    if rule_assessment not in ("agree", "adjust", "override"):
        rule_assessment = "agree"

    try:
        conf = round(max(0.0, min(1.0, float(data.get("confidence", 0.7)))), 2)
    except (TypeError, ValueError):
        conf = 0.7

    def _opt_float(val: Any) -> float | None:
        if val in (None, ""):
            return None
        try:
            v = float(val)
            return round(v, 1) if v > 0 else None
        except (TypeError, ValueError):
            return None

    reasons_raw = data.get("reasons") or []
    reasons = [str(x).strip() for x in reasons_raw if str(x).strip()][:4] if isinstance(reasons_raw, list) else []
    plan_raw = data.get("action_plan") or []
    action_plan = [str(x).strip() for x in plan_raw if str(x).strip()][:4] if isinstance(plan_raw, list) else []

    risk_warning = str(data.get("risk_warning") or "").strip()
    if guardrail_notes:
        g_txt = "；".join(guardrail_notes)
        risk_warning = f"{g_txt}。{risk_warning}" if risk_warning else g_txt

    result = {
        "ok": True,
        "holding_id": int(holding_id),
        "symbol": sym,
        "market": mkt,
        "name": holding.get("name") or sym,
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M"),
        "price_at_diagnosis": cur_px,
        "pnl_pct": pnl_pct,
        "weight_pct": weight_pct,
        "style_label": profile["style_label"],
        "action": action,
        "action_label": str(data.get("action_label") or ACTION_LABELS.get(action, "持有观望")),
        "stance": stance,
        "confidence": conf,
        "rule_assessment": rule_assessment,
        "summary": str(data.get("summary") or "").strip(),
        "reasons": reasons,
        "action_plan": action_plan,
        "risk_warning": risk_warning,
        "suggested_take_profit_pct": _opt_float(data.get("suggested_take_profit_pct")),
        "suggested_stop_loss_pct": _opt_float(data.get("suggested_stop_loss_pct")),
        "guardrail_notes": guardrail_notes,
        "model": res.model or llm_client.config.model,
        "total_tokens": res.total_tokens,
        "latency_ms": res.latency_ms,
    }
    if brain_store is not None:
        result = brain_store.save_holding_diagnosis(user_id, holding_id, sym, mkt, result)
    return result


PORTFOLIO_DIAGNOSIS_SYSTEM_PROMPT = """你是一家专业全市场投资机构的【组合配置与风控总监】。
你需要对用户的【整体持仓组合】进行宏观结构研判，并**严格区分「A股 / 场内股票与ETF」与「场外公募基金」两大板块**分别给出判断与操作建议。

必须遵守以下核心原则：
1. 【整体组合视角】：评估总盈亏、A股与场外基金的配置比例、风格均衡度（红利低波 vs 高波周期/成长）以及单标的仓位集中度（超过 max_single_weight_pct 必须重点警示并严禁建议继续重仓加仓）。
2. 【A股 / 场内股票与ETF 专属框架 (a_share_view)】：
   - 遵循 A股 T+1、100股整手、盘中波动与做T降本规则；
   - 区分高股息/红利低波稳健股（慢牛价格分位高属正常，切勿仅凭价格分位喊卖）与高波动周期/弹性股（深套重仓股优先反弹分批减仓/底仓做T降本，切忌盲目补仓或情绪化一键割肉）。
3. 【场外公募基金 专属框架 (fund_view)】：
   - 遵循 T+1 未知价申赎与 **7 天 1.5% 惩罚性赎回费红线**；
   - **严禁对场外基金建议日内做T或高频波段**！侧重中长期定投节奏（跌加涨减）、满7天份额的基金转换或宽波段止盈；若存在未满7天锁定份额，必须明确提示等待解锁。
4. 【禁止编造数据】：仅基于输入中的真实持仓、市值、占比、盈亏与技术指标作答；若某一板块当前无持仓，如实说明并给出配置建议。

请仅输出合法的 JSON 对象，格式如下：
{
  "overall_stance": "healthy|cautious|rebalance_needed|high_risk",
  "overall_label": "简短中文整体结论标签，如 结构失衡·需控仓再平衡 / 配置均衡·稳健持有",
  "confidence": 0.0到1.0的小数,
  "overall_summary": "2-3句话总结整体组合健康度、盈亏主因、A股与场外基金比例及最大集中度风险",
  "a_share_view": {
    "stance": "bullish|neutral|cautious|bearish",
    "label": "A股/场内板块一句话结论标签",
    "summary": "2句话概括A股/场内股票与ETF板块的当前结构、风格分化与风险点",
    "actions": ["A股板块可执行建议1（含具体标的与方向）", "A股板块可执行建议2"]
  },
  "fund_view": {
    "stance": "bullish|neutral|cautious|bearish",
    "label": "场外基金板块一句话结论标签",
    "summary": "2句话概括场外公募基金板块的定位、7天免罚状态与定投/配置性价比",
    "actions": ["场外基金可执行建议1（严守7天红线、禁止日内做T）", "场外基金可执行建议2"]
  },
  "rebalance_suggestions": ["跨板块/组合级调仓建议1", "跨板块/组合级调仓建议2"],
  "risk_warning": "1-2句话总结组合当前最核心的系统性/集中度风险"
}"""


async def diagnose_portfolio_with_ai(
    *,
    llm_client: LLMClient,
    radar_store,
    radar_engine,
    user_id: int,
    brain_cfg: dict[str, Any],
    brain_store: BrainStore | None = None,
) -> dict[str, Any]:
    """Run an LLM portfolio-level diagnosis explicitly separating A-share/exchange holdings and off-exchange funds."""
    holdings = [
        h for h in radar_store.list_holdings(user_id=user_id)
        if float(h.get("shares") or 0) > 0 and h.get("enabled", 1)
    ]
    if not holdings:
        raise ValueError("当前没有有效的持仓记录，无法进行整体研判")

    now_dt = _now_local(radar_engine.config.timezone_offset_hours)
    max_single_wt = float(brain_cfg.get("max_single_weight_pct", 30.0))

    enriched_rows: list[dict[str, Any]] = []
    total_cost = 0.0
    total_mv = 0.0

    for h in holdings:
        shares = float(h.get("shares") or 0.0)
        avg_cost = float(h.get("avg_cost") or 0.0)
        cur_px = float(h.get("last_price") or avg_cost or 0.0)
        cost_amt = round(avg_cost * shares, 2)
        mv = round(cur_px * shares, 2)
        pnl_amt = round(mv - cost_amt, 2)
        pnl_pct = round((cur_px - avg_cost) / avg_cost * 100.0, 2) if avg_cost > 0 else 0.0
        total_cost += cost_amt
        total_mv += mv

        try:
            snap = json.loads(h.get("last_indicators") or "{}")
        except ValueError:
            snap = {}

        eval_h = {
            **h,
            "last_price": cur_px,
            "cost_amount": cost_amt,
            "market_value": mv,
            "pnl_pct": pnl_pct,
        }
        profile = classify_holding_profile(eval_h, snap)
        adv = advise_holding_action(eval_h, h.get("last_percentile"), snap)
        mkt = str(h.get("market") or "cn").lower()
        is_fund = mkt == "fund"
        fl = h.get("fund_lots") if is_fund else None
        enriched_rows.append(
            {
                "id": int(h["id"]),
                "symbol": str(h["symbol"]),
                "market": mkt,
                "bucket": "fund" if is_fund else "a_share",
                "name": str(h.get("name") or h["symbol"]),
                "shares": shares,
                "avg_cost": avg_cost,
                "last_price": cur_px,
                "cost_amount": cost_amt,
                "market_value": mv,
                "pnl_amount": pnl_amt,
                "pnl_pct": pnl_pct,
                "style": profile["style"],
                "style_label": profile["style_label"],
                "ann_vol_1y": profile["ann_vol_1y"],
                "percentile_5y": h.get("last_percentile"),
                "drawdown_52w": snap.get("drawdown_52w"),
                "ma250_dev": snap.get("ma250_dev"),
                "rsi14": snap.get("rsi14"),
                "trend": snap.get("trend"),
                "rule_advice": adv.get("label"),
                "fund_all_locked": bool(isinstance(fl, dict) and fl.get("locked_shares", 0) > 0 and not fl.get("any_free")),
                "fund_free_shares": fl.get("free_shares") if isinstance(fl, dict) else None,
            }
        )

    for row in enriched_rows:
        row["weight_pct"] = round(row["market_value"] / total_mv * 100.0, 1) if total_mv > 0 else 0.0
        row["concentration_warning"] = row["weight_pct"] > max_single_wt

    a_rows = [r for r in enriched_rows if r["bucket"] == "a_share"]
    f_rows = [r for r in enriched_rows if r["bucket"] == "fund"]

    def _bucket_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        c = round(sum(r["cost_amount"] for r in rows), 2)
        v = round(sum(r["market_value"] for r in rows), 2)
        pnl = round(v - c, 2)
        pnl_pct = round(pnl / c * 100.0, 2) if c > 0 else 0.0
        wt = round(v / total_mv * 100.0, 1) if total_mv > 0 else 0.0
        return {
            "count": len(rows),
            "cost": c,
            "market_value": v,
            "weight_pct": wt,
            "pnl_amount": pnl,
            "pnl_pct": pnl_pct,
        }

    overall_pnl = round(total_mv - total_cost, 2)
    overall_pnl_pct = round(overall_pnl / total_cost * 100.0, 2) if total_cost > 0 else 0.0
    max_holding = max(enriched_rows, key=lambda r: r["weight_pct"])

    breakdown = {
        "overall": {
            "count": len(enriched_rows),
            "cost": round(total_cost, 2),
            "market_value": round(total_mv, 2),
            "pnl_amount": overall_pnl,
            "pnl_pct": overall_pnl_pct,
            "top_holding": {
                "symbol": max_holding["symbol"],
                "name": max_holding["name"],
                "weight_pct": max_holding["weight_pct"],
            },
            "concentration_warning": max_holding["weight_pct"] > max_single_wt,
        },
        "a_share": _bucket_stats(a_rows),
        "fund": _bucket_stats(f_rows),
    }

    payload = {
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M"),
        "max_single_weight_pct": max_single_wt,
        "breakdown": breakdown,
        "a_share_holdings": a_rows,
        "fund_holdings": f_rows,
        "user_style_preference": brain_cfg.get("custom_prompt", ""),
    }

    res = await llm_client.complete_json(
        PORTFOLIO_DIAGNOSIS_SYSTEM_PROMPT,
        f"请对以下用户整体持仓组合进行研判，并分别给出 A股/场内板块 与 场外公募基金板块 的判断与建议：\n{json.dumps(payload, ensure_ascii=False)}",
    )
    data = res.data or {}

    def _clean_bucket_view(raw_view: Any, default_label: str) -> dict[str, Any]:
        v = raw_view if isinstance(raw_view, dict) else {}
        stance = str(v.get("stance") or "neutral").strip().lower()
        if stance not in ("bullish", "neutral", "cautious", "bearish"):
            stance = "neutral"
        acts_raw = v.get("actions") or []
        acts = [str(x).strip() for x in acts_raw if str(x).strip()][:4] if isinstance(acts_raw, list) else []
        return {
            "stance": stance,
            "label": str(v.get("label") or default_label).strip(),
            "summary": str(v.get("summary") or "").strip(),
            "actions": acts,
        }

    overall_stance = str(data.get("overall_stance") or "cautious").strip().lower()
    if overall_stance not in ("healthy", "cautious", "rebalance_needed", "high_risk"):
        overall_stance = "cautious"

    try:
        conf = round(max(0.0, min(1.0, float(data.get("confidence", 0.72)))), 2)
    except (TypeError, ValueError):
        conf = 0.72

    reb_raw = data.get("rebalance_suggestions") or []
    rebalance_suggestions = [str(x).strip() for x in reb_raw if str(x).strip()][:4] if isinstance(reb_raw, list) else []

    a_view = _clean_bucket_view(data.get("a_share_view"), "A股/场内板块观望")
    f_view = _clean_bucket_view(data.get("fund_view"), "场外基金板块稳健持有")

    # Guardrail: ensure fund_view never recommends intraday T
    f_view["actions"] = [
        a for a in f_view["actions"] if "日内做T" not in a and "日内做t" not in a
    ] or f_view["actions"]

    result = {
        "ok": True,
        "as_of": now_dt.strftime("%Y-%m-%d %H:%M"),
        "overall_stance": overall_stance,
        "overall_label": str(data.get("overall_label") or "组合综合研判").strip(),
        "confidence": conf,
        "overall_summary": str(data.get("overall_summary") or "").strip(),
        "a_share_view": a_view,
        "fund_view": f_view,
        "rebalance_suggestions": rebalance_suggestions,
        "risk_warning": str(data.get("risk_warning") or "").strip(),
        "breakdown": breakdown,
        "model": res.model or llm_client.config.model,
        "total_tokens": res.total_tokens,
        "latency_ms": res.latency_ms,
    }
    if brain_store is not None:
        result = brain_store.save_portfolio_diagnosis(user_id, result, scope="all")
    return result
