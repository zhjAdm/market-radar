"""Rule-based multi-factor scoring for watchlist advice and market discovery."""

from __future__ import annotations

import math

DISCOVERY_CATEGORIES = {
    "broad": "宽基指数",
    "dividend": "红利价值",
    "sector": "行业主题",
    "global": "跨境港美",
    "hedge": "避险商品",
}

DISCOVERY_UNIVERSE: list[dict] = [
    # 宽基指数
    {"symbol": "510300", "market": "cn", "name": "沪深300ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "510500", "market": "cn", "name": "中证500ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "159915", "market": "cn", "name": "创业板ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "588000", "market": "cn", "name": "科创50ETF", "category": "broad", "val_low_pct": 20, "val_high_pct": 80},
    # 红利价值
    {"symbol": "512890", "market": "cn", "name": "红利低波ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    {"symbol": "510880", "market": "cn", "name": "红利ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    {"symbol": "561580", "market": "cn", "name": "央企红利ETF", "category": "dividend", "val_low_pct": 25, "val_high_pct": 85},
    # 行业主题
    {"symbol": "512480", "market": "cn", "name": "半导体ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512010", "market": "cn", "name": "医药ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "159928", "market": "cn", "name": "消费ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "512880", "market": "cn", "name": "证券ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512800", "market": "cn", "name": "银行ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "512660", "market": "cn", "name": "军工ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "516160", "market": "cn", "name": "新能源ETF", "category": "sector", "val_low_pct": 20, "val_high_pct": 80},
    # 跨境港美
    {"symbol": "513100", "market": "cn", "name": "纳指ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "513500", "market": "cn", "name": "标普500ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "513330", "market": "cn", "name": "恒生互联网ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "3033.HK", "market": "hk", "name": "恒生科技ETF", "category": "global", "val_low_pct": 20, "val_high_pct": 80},
    {"symbol": "QQQ", "market": "us", "name": "纳斯达克100 (QQQ)", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "SPY", "market": "us", "name": "标普500 (SPY)", "category": "global", "val_low_pct": 20, "val_high_pct": 85},
    # 避险商品
    {"symbol": "518880", "market": "cn", "name": "黄金ETF", "category": "hedge", "val_low_pct": 20, "val_high_pct": 85},
    {"symbol": "511090", "market": "cn", "name": "30年国债ETF", "category": "hedge", "val_low_pct": 20, "val_high_pct": 85},
]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


_DEFENSIVE_KEYWORDS = (
    "红利",
    "低波",
    "低波动",
    "银行",
    "央企",
    "国债",
    "短债",
    "政金债",
    "债",
    "货币",
    "黄金",
    "电力",
    "水电",
    "公用",
)


def classify_holding_profile(holding: dict, snap: dict | None = None) -> dict:
    """Classify a holding's asset style and compute volatility-adaptive risk parameters."""
    snap = snap or {}
    name = str(holding.get("name") or "")
    market = str(holding.get("market") or "cn").lower()
    ann_vol = snap.get("ann_vol_1y")
    atr_pct = snap.get("atr_pct")
    dd_52w = snap.get("drawdown_52w")
    max_dd_1y = snap.get("max_dd_1y")

    name_defensive = any(kw in name for kw in _DEFENSIVE_KEYWORDS)
    low_vol_signal = ann_vol is not None and float(ann_vol) <= 18.0 and (max_dd_1y is None or float(max_dd_1y) >= -15.0)
    high_vol_signal = (
        (ann_vol is not None and float(ann_vol) >= 35.0)
        or (atr_pct is not None and float(atr_pct) >= 3.5)
        or (dd_52w is not None and float(dd_52w) <= -30.0)
    )

    if high_vol_signal and not name_defensive:
        style = "high_vol"
        style_label = "高波周期/弹性"
        vol = float(ann_vol) if ann_vol is not None else 45.0
        tp = round(_clamp(vol * 0.45, 18.0, 30.0), 1)
        sl = round(_clamp(vol * 0.22, 10.0, 15.0), 1)
        ts = round(_clamp(vol * 0.16, 6.0, 10.0), 1)
        arm = round(max(8.0, ts), 1)
    elif name_defensive or low_vol_signal:
        style = "defensive_dividend"
        style_label = "红利/低波稳健"
        vol = float(ann_vol) if ann_vol is not None else (12.0 if market == "fund" else 18.0)
        tp = round(_clamp(vol * 0.75, 8.0, 14.0), 1)
        sl = round(_clamp(vol * 0.45, 5.0, 8.0), 1)
        ts = round(_clamp(vol * 0.30, 3.0, 5.0), 1)
        arm = round(max(5.0, ts), 1)
    else:
        style = "balanced"
        style_label = "常规均衡"
        tp, sl, ts, arm = 15.0, 8.0, 5.0, 6.0

    return {
        "style": style,
        "style_label": style_label,
        "ann_vol_1y": round(float(ann_vol), 1) if ann_vol is not None else None,
        "atr_pct": round(float(atr_pct), 2) if atr_pct is not None else None,
        "suggested_risk_params": {
            "take_profit_pct": tp,
            "stop_loss_pct": sl,
            "trailing_stop_pct": ts,
            "trailing_arm_pct": arm,
        },
    }


def score_item(
    percentile: float | None,
    snap: dict | None,
    change_pct: float | None = None,
) -> dict:
    """Compute a transparent 0-100 opportunity score and plain-language verdict.

    Higher score = more attractive accumulate/buy setup (low price percentile, oversold,
    turning momentum). Lower score = overheated / high-risk setup.
    """
    snap = snap or {}
    if percentile is None and not snap:
        return {
            "score": None,
            "level": "待刷新",
            "action": "pending",
            "tone": "neutral",
            "reasons": [],
            "summary": "刷新行情后自动生成综合评估",
            "dimensions": {},
        }

    reasons: list[str] = []

    # 1. Long-term price percentile (-25 .. +25)
    long_score = 0.0
    long_zone = "mid"
    if percentile is not None:
        if percentile <= 10:
            long_score = 25.0
            long_zone = "low"
            reasons.append(f"近5年极低位({percentile:.1f}%)")
        elif percentile <= 20:
            long_score = 20.0
            long_zone = "low"
            reasons.append(f"近5年低位({percentile:.1f}%)")
        elif percentile <= 35:
            long_score = 10.0
            long_zone = "low_mid"
            reasons.append(f"近5年偏低({percentile:.1f}%)")
        elif percentile >= 90:
            long_score = -25.0
            long_zone = "high"
            reasons.append(f"近5年极高位({percentile:.1f}%)")
        elif percentile >= 80:
            long_score = -20.0
            long_zone = "high"
            reasons.append(f"近5年高位({percentile:.1f}%)")
        elif percentile >= 65:
            long_score = -10.0
            long_zone = "high_mid"
            reasons.append(f"近5年偏高({percentile:.1f}%)")

    # Adjust bare 5Y price percentile for deeply crashed cyclicals or steady low-vol uptrends
    dd_52w_val = snap.get("drawdown_52w")
    ma250_dev_val = snap.get("ma250_dev")
    ann_vol_val = snap.get("ann_vol_1y")
    rsi_val = snap.get("rsi14")
    if long_score < 0 and dd_52w_val is not None and dd_52w_val <= -30.0 and (ma250_dev_val is None or ma250_dev_val <= -15.0):
        long_score = 0.0
        long_zone = "mid"
        reasons = [r for r in reasons if "近5年" not in r]
    elif (
        long_score < 0
        and ann_vol_val is not None
        and ann_vol_val <= 15.0
        and (ma250_dev_val is None or ma250_dev_val < 12.0)
        and (rsi_val is None or rsi_val < 65.0)
    ):
        long_score = round(long_score * 0.4, 1)
        long_zone = "mid"

    # 2. Short-term mean-reversion (-18 .. +18)
    short_score = 0.0
    rsi = snap.get("rsi14")
    boll = snap.get("boll_pct_b")
    kdj_j = snap.get("kdj_j")

    if rsi is not None:
        if rsi <= 25:
            short_score += 8.0
            reasons.append(f"RSI深度超卖({rsi:.1f})")
        elif rsi <= 35:
            short_score += 5.0
            reasons.append(f"RSI偏冷({rsi:.1f})")
        elif rsi >= 75:
            short_score -= 8.0
            reasons.append(f"RSI深度超买({rsi:.1f})")
        elif rsi >= 65:
            short_score -= 5.0
            reasons.append(f"RSI偏热({rsi:.1f})")

    if boll is not None:
        if boll <= 0:
            short_score += 7.0
            reasons.append(f"布林破下轨({boll:.1f}%)")
        elif boll <= 20:
            short_score += 4.0
            reasons.append(f"布林近下轨({boll:.1f}%)")
        elif boll >= 100:
            short_score -= 7.0
            reasons.append(f"布林破上轨({boll:.1f}%)")
        elif boll >= 80:
            short_score -= 4.0
            reasons.append(f"布林近上轨({boll:.1f}%)")

    if kdj_j is not None:
        if kdj_j < 0:
            short_score += 5.0
            reasons.append(f"KDJ超卖(J={kdj_j:.1f})")
        elif kdj_j <= 20:
            short_score += 3.0
        elif kdj_j > 100:
            short_score -= 5.0
            reasons.append(f"KDJ超买(J={kdj_j:.1f})")
        elif kdj_j >= 80:
            short_score -= 3.0

    short_score = _clamp(short_score, -18.0, 18.0)

    # 3. Trend & momentum (-10 .. +10)
    trend_score = 0.0
    macd_state = snap.get("macd_state")
    trend = snap.get("trend")
    adx = snap.get("adx14")

    if macd_state == "金叉区·零轴下":
        trend_score += 5.0
        reasons.append("MACD水下金叉")
    elif macd_state == "金叉区·零轴上":
        trend_score += 4.0
        reasons.append("MACD强势金叉")
    elif macd_state == "死叉区·零轴上":
        trend_score -= 3.0
    elif macd_state == "死叉区·零轴下":
        trend_score -= 5.0
        reasons.append("MACD弱势偏空")

    if trend == "多头":
        trend_score += 3.0
        if adx is not None and adx >= 25:
            trend_score += 2.0
    elif trend == "空头":
        trend_score -= 3.0
        if adx is not None and adx >= 25:
            trend_score -= 2.0

    trend_score = _clamp(trend_score, -10.0, 10.0)

    # 4. Drawdown & daily move supplement (-5 .. +7)
    dd_score = 0.0
    dd = snap.get("drawdown_52w")
    if dd is not None:
        if dd <= -20:
            dd_score += 5.0
            reasons.append(f"距52周高回撤{dd:.1f}%")
        elif dd <= -10:
            dd_score += 3.0
        elif dd >= -1.5:
            dd_score -= 2.0

    if change_pct is not None:
        if change_pct <= -2.5:
            dd_score += 2.0
        elif change_pct >= 3.0:
            dd_score -= 2.0

    dd_score = _clamp(dd_score, -5.0, 7.0)

    score = int(round(_clamp(50.0 + long_score + short_score + trend_score + dd_score, 0.0, 100.0)))

    if score >= 75:
        level, action, tone = "重点关注", "buy_strong", "good"
    elif score >= 62:
        level, action, tone = "偏低关注", "buy", "good"
    elif score >= 39:
        level, action, tone = "中性观望", "hold", "neutral"
    elif score >= 26:
        level, action, tone = "偏高谨慎", "caution", "warn"
    else:
        level, action, tone = "高位警惕", "sell_warn", "bad"

    summary = _build_summary(long_zone, short_score, trend_score, score)

    return {
        "score": score,
        "level": level,
        "action": action,
        "tone": tone,
        "reasons": reasons[:4],
        "summary": summary,
        "dimensions": {
            "long_term": round(long_score, 1),
            "short_term": round(short_score, 1),
            "trend": round(trend_score, 1),
            "drawdown": round(dd_score, 1),
        },
    }


def _build_summary(long_zone: str, short_score: float, trend_score: float, score: int) -> str:
    if long_zone == "low":
        if short_score >= 6:
            return "长期低位叠加短线超卖，性价比较高，可分批观察"
        if trend_score >= 4:
            return "长期处于低位且动能转强，具备左侧/右侧关注价值"
        return "长期价格分位较低，安全边际相对较好，适合定投观察"
    if long_zone == "high":
        if short_score <= -6:
            return "长期高位且短线偏热，追高风险较大，注意分批止盈"
        if short_score >= 6:
            return "长期高位但短线明显回调，宜控制仓位等待更佳位置"
        return "长期处于近5年高位区间，注意仓位管理与回撤风险"
    if score >= 65:
        return "短线回调充分或动能向好，可结合趋势择机关注"
    if score <= 35:
        return "短线偏热或趋势偏弱，建议谨慎追高、以观察为主"
    return "长期与短线指标整体中性，建议继续观察或按计划执行"


def format_recommendations_push(items: list[dict], top_n: int = 5) -> tuple[str, str]:
    """Format top-ranked discovery opportunities for Bark push notification."""
    scored = [x for x in items if (x.get("recommendation") or {}).get("score") is not None]
    scored.sort(key=lambda x: x["recommendation"]["score"], reverse=True)
    top = scored[:top_n]
    title = f"🎯 今日机会雷达 Top {len(top)}"
    if not top:
        return title, "暂无可评分标的，请先执行一次全市场机会扫描。"
    blocks: list[str] = []
    for idx, it in enumerate(top, 1):
        rec = it["recommendation"]
        pct = it.get("change_pct")
        chg = f"{pct:+.2f}%" if pct is not None else "—"
        p5 = f"5年分位 {it['percentile']:.1f}%" if it.get("percentile") is not None else ""
        reasons = "、".join((rec.get("reasons") or [])[:3])

        row1 = f"{idx}. {it['name']}({it['symbol']}) · {rec['score']}分 [{rec['level']}]"
        row2_parts = [f"现价 {it.get('price', '—')} ({chg})"]
        if p5:
            row2_parts.append(p5)
        card = [row1, " · ".join(row2_parts)]
        if reasons:
            card.append(f"理由：{reasons}")
        blocks.append("\n".join(card))
    blocks.append("注：基于价格分位与技术指标量化打分，仅供参考")
    return title, "\n\n".join(blocks)


# --- Off-exchange public fund momentum rotation & smart DCA advisor ---

FUND_ROTATION_UNIVERSE: list[dict] = [
    {"symbol": "110020", "market": "fund", "name": "易方达沪深300联接A", "role": "A股宽基", "defensive": False},
    {"symbol": "005094", "market": "fund", "name": "万家中证红利联接A", "role": "红利价值", "defensive": False},
    {"symbol": "110026", "market": "fund", "name": "易方达创业板联接A", "role": "成长弹性", "defensive": False},
    {"symbol": "012804", "market": "fund", "name": "华夏恒生科技联接A", "role": "港股科技", "defensive": False},
    {"symbol": "050025", "market": "fund", "name": "博时标普500联接A", "role": "美股宽基", "defensive": False},
    {"symbol": "161130", "market": "fund", "name": "易方达纳指100联接A", "role": "美股科技", "defensive": False},
    {"symbol": "000216", "market": "fund", "name": "华安黄金易联接C", "role": "黄金避险", "defensive": False},
    {"symbol": "004672", "market": "fund", "name": "博时安悦短债A", "role": "短债防守", "defensive": True},
]


def evaluate_fund_metrics(closes: list[float]) -> dict:
    """Compute 20d/60d momentum, volatility, MA20/MA250 deviation, and smart DCA multiplier."""
    valid = [float(c) for c in closes if isinstance(c, (int, float)) and c > 0]
    n = len(valid)
    if n < 21:
        return {
            "ret_20d": None,
            "ret_60d": None,
            "vol_20d": None,
            "momentum_score": None,
            "above_ma20": None,
            "ma250_dev": None,
            "dca_mult": 1.0,
            "dca_label": "常规 1.0x",
        }

    cur = valid[-1]
    ret_20d = (cur / valid[-21] - 1.0) * 100.0
    ret_60d = (cur / valid[-61] - 1.0) * 100.0 if n >= 61 else None

    daily_rets = [
        (valid[i] / valid[i - 1] - 1.0) * 100.0
        for i in range(n - 20, n)
        if valid[i - 1] > 0
    ]
    mean_r = sum(daily_rets) / len(daily_rets) if daily_rets else 0.0
    var = sum((r - mean_r) ** 2 for r in daily_rets) / len(daily_rets) if daily_rets else 0.0
    vol_20d = math.sqrt(var)

    ma20 = sum(valid[-20:]) / 20.0
    above_ma20 = cur >= ma20

    # Risk-adjusted momentum score: reward strong 20d return with smoother path.
    mom_score = ret_20d / max(vol_20d, 0.5)
    if ret_60d is not None:
        mom_score = mom_score * 0.75 + (ret_60d / max(vol_20d * 2.0, 1.0)) * 0.25

    ma250_dev = None
    dca_mult = 1.0
    dca_label = "常规 1.0x"
    if n >= 120:
        win = valid[-250:] if n >= 250 else valid[-120:]
        ma_long = sum(win) / len(win)
        ma250_dev = (cur / ma_long - 1.0) * 100.0
        if ma250_dev <= -15.0:
            dca_mult = 2.0
            dca_label = "加倍定投 2.0x"
        elif ma250_dev <= -5.0:
            dca_mult = 1.5
            dca_label = "加大定投 1.5x"
        elif ma250_dev >= 15.0:
            dca_mult = 0.5
            dca_label = "高位减投 0.5x"

    return {
        "ret_20d": round(ret_20d, 2),
        "ret_60d": round(ret_60d, 2) if ret_60d is not None else None,
        "vol_20d": round(vol_20d, 2),
        "momentum_score": round(mom_score, 2),
        "above_ma20": above_ma20,
        "ma250_dev": round(ma250_dev, 1) if ma250_dev is not None else None,
        "dca_mult": dca_mult,
        "dca_label": dca_label,
    }


def rank_fund_rotation(rows: list[dict], *, top_n: int = 2) -> dict:
    """Rank fund rotation candidates and decide risk-on Top N vs defensive bond mode."""
    risk_rows = [r for r in rows if not r.get("defensive")]
    def_rows = [r for r in rows if r.get("defensive")]

    risk_rows.sort(
        key=lambda r: (
            r.get("momentum_score") is not None,
            r.get("momentum_score") if r.get("momentum_score") is not None else -9999.0,
        ),
        reverse=True,
    )

    eligible = [
        r for r in risk_rows
        if r.get("ret_20d") is not None and r["ret_20d"] > 0 and r.get("above_ma20")
    ]
    defensive_mode = len(eligible) == 0

    selected_symbols = (
        {r["symbol"] for r in def_rows[:1]}
        if defensive_mode
        else {r["symbol"] for r in eligible[:top_n]}
    )

    ordered = risk_rows + def_rows
    out_items: list[dict] = []
    for r in ordered:
        copy = dict(r)
        if r["symbol"] in selected_symbols:
            copy["signal"] = "defensive" if defensive_mode else "hold"
            copy["signal_label"] = "建议防守持有" if defensive_mode else "轮动建议持有"
        elif r.get("defensive"):
            copy["signal"] = "standby"
            copy["signal_label"] = "防守备用"
        else:
            copy["signal"] = "watch"
            copy["signal_label"] = "观望/轮出"
        out_items.append(copy)

    if defensive_mode:
        advice = "当前全部风险资产基金 20 日动量转弱或跌破 MA20，建议切入短债防守（注意避开持有未满 7 天 1.5% 赎回费）。"
    else:
        picks = "、".join(f"{r['name']}({r['symbol']})" for r in eligible[:top_n])
        advice = f"当前最强轮动标的：{picks}（建议每 1–2 周调仓一次，避开 7 天 1.5% 短期赎回费）。"

    return {
        "defensive_mode": defensive_mode,
        "advice": advice,
        "items": out_items,
    }


def format_fund_rotation_push(rotation: dict) -> tuple[str, str]:
    """Format fund momentum rotation + smart DCA summary for Bark push."""
    defensive = bool(rotation.get("defensive_mode"))
    title = "🛡️ 基金轮动：建议短债防守" if defensive else "🔄 基金动量轮动与定投建议"
    items = rotation.get("items") or []
    if not items:
        return title, "暂无基金轮动数据，请先执行一次基金轮动扫描。"
    blocks = [rotation.get("advice") or ""]
    for idx, it in enumerate(items, 1):
        r20 = f"{it['ret_20d']:+.2f}%" if it.get("ret_20d") is not None else "—"
        score = f"{it['momentum_score']:.2f}" if it.get("momentum_score") is not None else "—"
        tag = "✅ " if it.get("signal") in ("hold", "defensive") else "▫️ "
        head = f"{tag}{idx}. {it['name']}({it['symbol']}) · {it.get('signal_label', '')}"
        meta = f"20日 {r20} · 动量分 {score} · 定投 {it.get('dca_label', '1.0x')}"
        blocks.append(f"{head}\n{meta}")
    return title, "\n\n".join(b for b in blocks if b)


def advise_watchlist_action(
    percentile: float | None,
    snap: dict | None = None,
    change_pct: float | None = None,
    rec: dict | None = None,
) -> dict:
    """Produce a clear, evidence-backed buy/watch/avoid action hint for watchlist items."""
    snap = snap or {}
    rec = rec or score_item(percentile, snap, change_pct)
    score = rec.get("score")
    rsi = snap.get("rsi14")
    reasons = rec.get("reasons") or []
    reason_text = "、".join(reasons[:3]) if reasons else "指标处于常规区间"

    if score is None:
        return {
            "action": "watch",
            "label": "⚪ 待刷新行情",
            "tone": "neutral",
            "reason": "刷新行情与日线后自动生成买卖提示",
            "push_rule": None,
        }

    if score >= 70 or (percentile is not None and percentile <= 20 and rsi is not None and rsi <= 35):
        return {
            "action": "buy",
            "label": "🟢 适合分批买入",
            "tone": "good",
            "reason": f"综合 {score} 分（{reason_text}），具备左侧/低位分批建仓性价比",
            "push_rule": "action_buy",
        }
    if score >= 62:
        return {
            "action": "buy_watch",
            "label": "🟢 偏低可关注买点",
            "tone": "good",
            "reason": f"综合 {score} 分（{reason_text}），可结合定投或回调分批介入",
            "push_rule": None,
        }
    if score <= 30 or (percentile is not None and percentile >= 85 and rsi is not None and rsi >= 70):
        return {
            "action": "avoid",
            "label": "🔴 偏高慎追 / 留意卖点",
            "tone": "warn",
            "reason": f"综合 {score} 分（{reason_text}），短期追高盈亏比偏弱",
            "push_rule": "action_avoid",
        }
    if score <= 38:
        return {
            "action": "caution",
            "label": "🟠 偏高暂缓买入",
            "tone": "warn",
            "reason": f"综合 {score} 分（{reason_text}），建议等待回调再看",
            "push_rule": None,
        }
    return {
        "action": "watch",
        "label": "⚪ 观望等待",
        "tone": "neutral",
        "reason": f"综合 {score} 分（{reason_text}），暂未出现明显买卖极值",
        "push_rule": None,
    }


def advise_holding_action(
    holding: dict,
    percentile: float | None = None,
    snap: dict | None = None,
) -> dict:
    """Produce a clear sell/add/hold action hint combining position PnL, targets, and market state."""
    snap = snap or {}
    pnl_pct = holding.get("pnl_pct")
    dd_peak = holding.get("drawdown_from_peak_pct")
    avg_cost = float(holding.get("avg_cost") or 0)
    peak_price = float(holding.get("peak_price") or 0)
    rsi = snap.get("rsi14")
    is_fund = holding.get("market") == "fund"
    holding_days = holding.get("holding_days")
    fund_lots = holding.get("fund_lots")
    if is_fund and isinstance(fund_lots, dict):
        free_sh = float(fund_lots.get("free_shares") or 0)
        locked_sh = float(fund_lots.get("locked_shares") or 0)
        fund_all_locked = free_sh <= 1e-6 and locked_sh > 1e-6
        fund_partial_locked = free_sh > 1e-6 and locked_sh > 1e-6
        next_unlock_d = fund_lots.get("next_unlock_date")
        next_unlock_days = int(fund_lots.get("next_unlock_days") or 0)
    else:
        free_sh = 0.0
        locked_sh = 0.0
        fund_all_locked = bool(is_fund and holding_days is not None and holding_days < 7)
        fund_partial_locked = False
        next_unlock_d = None
        next_unlock_days = max(1, 7 - int(holding_days)) if fund_all_locked and holding_days is not None else 0

    if pnl_pct is None:
        return {
            "action": "hold",
            "label": "⚪ 待刷新行情",
            "tone": "neutral",
            "reason": "点击「刷新持仓」后生成实时买卖建议",
            "push_rule": None,
        }

    profile = classify_holding_profile(holding, snap)
    is_defensive = profile["style"] == "defensive_dividend"
    ma250_dev = snap.get("ma250_dev")
    peak_gain_pct = ((peak_price / avg_cost - 1.0) * 100.0) if (peak_price > 0 and avg_cost > 0) else 0.0
    arm_pct = float(profile["suggested_risk_params"]["trailing_arm_pct"])

    # 1. Hard stop-loss (distinguish ordinary stop-loss vs deeply trapped holdings)
    if holding.get("stop_loss_pct") is not None:
        sl = abs(float(holding["stop_loss_pct"]))
        if pnl_pct <= -sl:
            if pnl_pct <= -20.0:
                return {
                    "action": "review",
                    "label": "⚠️ 深度浮亏，建议制定回本/减仓计划",
                    "tone": "warn",
                    "reason": (
                        f"当前浮亏 {pnl_pct:.2f}%（远超常规止损线 -{sl:.1f}%），机械一键清仓意义有限；"
                        "建议结合「回本策略」或「AI 研判」分批降本、反弹减仓并重设风控底线"
                    ),
                    "push_rule": "stop_loss",
                    "risk_profile": profile,
                }
            return {
                "action": "sell",
                "label": "🛑 触及止损，建议减仓/止损",
                "tone": "warn",
                "reason": f"当前浮亏 {pnl_pct:.2f}%，已跌破设定止损线 -{sl:.1f}%",
                "push_rule": "stop_loss",
                "risk_profile": profile,
            }

    # 2. Trailing stop from peak: MUST be currently profitable AND peak gain reached arming threshold
    if (
        holding.get("trailing_stop_pct") is not None
        and pnl_pct > 0
        and peak_price > avg_cost
        and dd_peak is not None
    ):
        ts = abs(float(holding["trailing_stop_pct"]))
        effective_arm = max(ts, arm_pct)
        if peak_gain_pct >= effective_arm and dd_peak >= ts:
            if fund_all_locked:
                return {
                    "action": "hold",
                    "label": f"⏳ 触及移动止盈（等满7天，还差{next_unlock_days}天）",
                    "tone": "warn",
                    "reason": f"自高点 {peak_price} 回撤 {dd_peak:.2f}%，但全部份额未满7天（赎回收1.5%惩罚费），建议满7天后再评估",
                    "push_rule": None,
                    "risk_profile": profile,
                }
            return {
                "action": "sell",
                "label": "📉 触发移动止盈，建议锁定利润",
                "tone": "warn",
                "reason": (
                    f"曾浮盈 +{peak_gain_pct:.1f}%（高点 {peak_price}），现回撤 {dd_peak:.2f}%（阈值 {ts:.1f}%），"
                    f"当前浮盈 +{pnl_pct:.2f}%，建议锁定利润"
                ),
                "push_rule": "trailing_stop",
                "risk_profile": profile,
            }

    # 3. Hard take-profit target (lot-aware for multi-buy mutual funds!)
    if holding.get("take_profit_pct") is not None:
        tp = float(holding["take_profit_pct"])
        if pnl_pct >= tp:
            if fund_all_locked:
                return {
                    "action": "hold",
                    "label": f"🎯 达止盈线（等满7天，还差{next_unlock_days}天）",
                    "tone": "good",
                    "reason": f"当前浮盈 +{pnl_pct:.2f}%，但全部份额均未满7天（赎回收1.5%惩罚费），建议等解锁后再卖",
                    "push_rule": None,
                    "risk_profile": profile,
                }
            if fund_partial_locked:
                return {
                    "action": "sell",
                    "label": f"🎯 达止盈线：先卖已满7天 {free_sh:.2f} 份",
                    "tone": "good",
                    "reason": f"当前浮盈 +{pnl_pct:.2f}%（目标 +{tp:.1f}%）；按FIFO可先免惩罚费赎回 {free_sh:.2f} 份，其余 {locked_sh:.2f} 份于 {next_unlock_d} 解锁",
                    "push_rule": "take_profit",
                    "risk_profile": profile,
                }
            return {
                "action": "sell",
                "label": "🎯 达到止盈目标，建议分批卖出",
                "tone": "good",
                "reason": f"当前浮盈 +{pnl_pct:.2f}%，已达设定目标 +{tp:.1f}%",
                "push_rule": "take_profit",
                "risk_profile": profile,
            }

    # 4. Fund all-locked < 7 days soft notice
    if fund_all_locked:
        rem = max(1, next_unlock_days)
        unlock_note = f"（首批 {next_unlock_d} 解锁）" if next_unlock_d else ""
        return {
            "action": "hold",
            "label": f"⏳ 全部份额未满7天（还差{rem}天免惩罚费）",
            "tone": "neutral",
            "reason": f"当前浮盈 {pnl_pct:+.2f}%；场外公募持有不足7自然日赎回收1.5%惩罚费{unlock_note}，暂建议持有",
            "push_rule": None,
            "risk_profile": profile,
        }

    # 5. Market-driven high-zone profit-taking hint (avoid false alarms on slow-bull defensive/dividend assets)
    if is_defensive:
        high_pct = (
            percentile is not None
            and percentile >= 90
            and ma250_dev is not None
            and float(ma250_dev) >= 20.0
        )
    else:
        high_pct = percentile is not None and percentile >= 80
    high_rsi = rsi is not None and rsi >= 72
    if pnl_pct >= 8.0 and (high_pct or high_rsi):
        ev = []
        if high_pct:
            ev.append(f"近5年高位({percentile:.1f}%)")
        if high_rsi:
            ev.append(f"RSI超买({rsi:.1f})")
        lot_note = f"（可先卖已满7天的 {free_sh:.2f} 份，避开未满7天 {locked_sh:.2f} 份的1.5%惩罚费）" if fund_partial_locked else ""
        return {
            "action": "sell",
            "label": "🔴 高位超买，可考虑分批止盈",
            "tone": "warn",
            "reason": f"已有浮盈 +{pnl_pct:.2f}% 且处于{'、'.join(ev)}，可考虑逢高兑现部分利润{lot_note}",
            "push_rule": "advice_high_sell",
            "risk_profile": profile,
        }

    # 6. Market-driven low-zone add-on hint
    low_pct = percentile is not None and percentile <= 25
    low_rsi = rsi is not None and rsi <= 32
    if pnl_pct <= -5.0 and (low_pct or low_rsi):
        ev = []
        if low_pct:
            ev.append(f"近5年低位({percentile:.1f}%)")
        if low_rsi:
            ev.append(f"RSI超卖({rsi:.1f})")
        return {
            "action": "add",
            "label": "🟢 低位超卖，可考虑分批补仓",
            "tone": "good",
            "reason": f"当前浮亏 {pnl_pct:.2f}% 但处于{'、'.join(ev)}，可按计划分批补仓摊薄成本",
            "push_rule": "advice_low_add",
            "risk_profile": profile,
        }

    if pnl_pct >= 5.0:
        return {
            "action": "hold",
            "label": "✅ 盈利持有中，继续跟踪",
            "tone": "good",
            "reason": f"当前浮盈 +{pnl_pct:.2f}%，未触及止盈或高位超买信号",
            "push_rule": None,
            "risk_profile": profile,
        }
    return {
        "action": "hold",
        "label": "⏸️ 继续持有观望",
        "tone": "neutral",
        "reason": f"当前浮盈亏 {pnl_pct:+.2f}%（{profile['style_label']}），暂未触及止盈/止损或极端区间",
        "push_rule": None,
        "risk_profile": profile,
    }


def simulate_averaging_down(
    *,
    shares: float,
    avg_cost: float,
    current_price: float,
    market: str = "cn",
    add_amount: float | None = None,
    add_price: float | None = None,
    target_loss_pct: float | None = None,
    fee_rate_pct: float | None = None,
) -> dict:
    """Forward or reverse averaging-down (补仓摊薄成本) simulator.

    - Forward mode (``add_amount`` given): compute new avg cost, new PnL%, and new breakeven gain%.
    - Reverse mode (``target_loss_pct`` given, positive number like 5.0 meaning -5%): compute
      required capital and shares to narrow floating loss to ``-target_loss_pct``.
    - ``fee_rate_pct`` (optional, e.g. ``0.15`` for 0.15% fund subscription fee): accounts for
      out-of-pocket fee so new average cost reflects true total cost.
    """
    shares = float(shares or 0)
    avg_cost = float(avg_cost or 0)
    cur_px = float(current_price or 0)
    buy_px = float(add_price) if add_price is not None and float(add_price) > 0 else cur_px
    fee_pct = float(fee_rate_pct) if fee_rate_pct is not None and str(fee_rate_pct) != "" else 0.0

    if shares <= 0 or avg_cost <= 0 or cur_px <= 0 or buy_px <= 0:
        raise ValueError("持仓份额、成本价、现价与补仓价必须大于 0")
    if fee_pct < 0 or fee_pct >= 10.0:
        raise ValueError("申购/交易费率必须在 0% 到 10% 之间")

    mkt = str(market or "cn").lower()
    is_exchange = mkt in ("cn",)
    is_fund = mkt == "fund"
    is_hk = mkt == "hk"
    fee_rate = fee_pct / 100.0
    eff_buy_px = buy_px * (1.0 + fee_rate)

    old_cost_amt = shares * avg_cost
    old_pnl_pct = (cur_px / avg_cost - 1.0) * 100.0
    old_breakeven_pct = max(0.0, (avg_cost / cur_px - 1.0) * 100.0)

    if target_loss_pct is not None and add_amount is None:
        tgt_loss = abs(float(target_loss_pct))
        if tgt_loss >= abs(old_pnl_pct) and old_pnl_pct < 0:
            raise ValueError(f"目标浮亏 (-{tgt_loss:.1f}%) 必须小于当前浮亏 ({old_pnl_pct:.1f}%)")
        # Target new avg_cost such that (cur_px / target_cost - 1) == -tgt_loss / 100
        denom = 1.0 - tgt_loss / 100.0
        if denom <= 0:
            raise ValueError("目标浮亏比例无效")
        target_cost = cur_px / denom
        if eff_buy_px >= target_cost:
            raise ValueError(
                f"含费补仓价 ({eff_buy_px:.4f}) 高于或等于目标成本价 ({target_cost:.4f})，无法通过补仓达到该目标"
            )
        raw_need_shares = shares * (avg_cost - target_cost) / (target_cost - eff_buy_px)
        if is_exchange:
            need_shares = float(max(100, int((raw_need_shares + 99.9999) // 100) * 100))
        else:
            need_shares = round(raw_need_shares, 2)
        gross_amt = round(need_shares * eff_buy_px, 2)
        fee_amount = round(gross_amt - need_shares * buy_px, 2) if fee_rate > 0 else 0.0
        add_amount = gross_amt
        add_shares = need_shares
        mode = "reverse"
    else:
        amt = float(add_amount or 0)
        if amt <= 0:
            raise ValueError("补仓金额必须大于 0")
        raw_shares = amt / eff_buy_px
        if is_exchange:
            lot_shares = int(raw_shares // 100) * 100
            add_shares = float(lot_shares) if lot_shares >= 100 else round(raw_shares, 2)
            trade_amt = add_shares * buy_px
            fee_amount = round(trade_amt * fee_rate, 2) if fee_rate > 0 else 0.0
            actual_amt = round(trade_amt + fee_amount, 2)
        else:
            net_amt = amt / (1.0 + fee_rate)
            add_shares = round(net_amt / buy_px, 2)
            fee_amount = round(amt - net_amt, 2) if fee_rate > 0 else 0.0
            actual_amt = round(amt, 2)
        add_amount = actual_amt
        mode = "forward"

    new_shares = shares + add_shares
    new_cost_amt = old_cost_amt + add_amount
    new_avg_cost = new_cost_amt / new_shares
    new_pnl_pct = (cur_px / new_avg_cost - 1.0) * 100.0
    new_breakeven_pct = max(0.0, (new_avg_cost / cur_px - 1.0) * 100.0)
    cost_drop = avg_cost - new_avg_cost
    cost_drop_pct = (cost_drop / avg_cost) * 100.0

    warnings: list[str] = []
    if is_exchange and add_shares < 100:
        warnings.append("A股/ETF 场内买入最低 100 股/份，当前金额不足 1 手，已按理论份额试算")
    if is_hk:
        warnings.append("港股每手股数因标的而异，当前按理论股数试算，实际下单请按每手股数对齐")
    if is_fund and fee_pct >= 1.0:
        warnings.append(f"申购费率较高（{fee_pct:.2f}%），建议核对渠道 1 折费率或评估 C 类份额")
    if add_amount > old_cost_amt:
        warnings.append(f"本次补仓金额（¥{add_amount:.0f}）超过原持仓成本（¥{old_cost_amt:.0f}），注意单标的仓位过重风险")
    if new_breakeven_pct >= 25.0:
        warnings.append(f"补仓后回本仍需上涨 +{new_breakeven_pct:.1f}%，建议先确认标的基本面与止损纪律")

    return {
        "mode": mode,
        "market": mkt,
        "add_price": round(buy_px, 4),
        "add_amount": round(add_amount, 2),
        "add_shares": round(add_shares, 2),
        "fee_rate_pct": round(fee_pct, 4),
        "fee_amount": round(fee_amount, 2),
        "old_avg_cost": round(avg_cost, 4),
        "new_avg_cost": round(new_avg_cost, 4),
        "cost_drop": round(cost_drop, 4),
        "cost_drop_pct": round(cost_drop_pct, 2),
        "old_shares": round(shares, 2),
        "new_shares": round(new_shares, 2),
        "old_cost_amount": round(old_cost_amt, 2),
        "new_cost_amount": round(new_cost_amt, 2),
        "old_pnl_pct": round(old_pnl_pct, 2),
        "new_pnl_pct": round(new_pnl_pct, 2),
        "old_breakeven_pct": round(old_breakeven_pct, 2),
        "new_breakeven_pct": round(new_breakeven_pct, 2),
        "warnings": warnings,
    }


def _extract_fund_lock_info(holding: dict) -> dict:
    """Extract FIFO 7-day lock status for an off-exchange mutual fund holding."""
    holding_days = holding.get("holding_days")
    fund_lots = holding.get("fund_lots")
    if isinstance(fund_lots, dict):
        free_sh = float(fund_lots.get("free_shares") or 0)
        locked_sh = float(fund_lots.get("locked_shares") or 0)
        return {
            "has_lots": True,
            "free_shares": round(free_sh, 2),
            "locked_shares": round(locked_sh, 2),
            "all_locked": free_sh <= 1e-6 and locked_sh > 1e-6,
            "partial_locked": free_sh > 1e-6 and locked_sh > 1e-6,
            "next_unlock_date": fund_lots.get("next_unlock_date"),
            "next_unlock_days": int(fund_lots.get("next_unlock_days") or 0),
        }
    all_locked = bool(holding_days is not None and holding_days < 7)
    return {
        "has_lots": False,
        "free_shares": 0.0 if all_locked else round(float(holding.get("shares") or 0), 2),
        "locked_shares": round(float(holding.get("shares") or 0), 2) if all_locked else 0.0,
        "all_locked": all_locked,
        "partial_locked": False,
        "next_unlock_date": None,
        "next_unlock_days": max(1, 7 - int(holding_days)) if all_locked and holding_days is not None else 0,
    }


def _build_fund_recovery_plans(
    *,
    shares: float,
    avg_cost: float,
    cur_px: float,
    cost_amt: float,
    loss_abs: float,
    verdict: str,
    lock_info: dict,
) -> list[dict]:
    """Build 4 quantified recovery plans tailored to off-exchange mutual fund rules."""
    free_sh = lock_info["free_shares"]
    locked_sh = lock_info["locked_shares"]
    all_locked = lock_info["all_locked"]
    partial_locked = lock_info["partial_locked"]
    unlock_date = lock_info["next_unlock_date"]
    unlock_days = lock_info["next_unlock_days"]

    # Plan 1: Smart DCA / staged subscription (replaces intraday T)
    dca_tranche = max(100.0, round(cost_amt * 0.10, 0))
    dca_5_total = dca_tranche * 5
    dca_new_shares = shares + dca_5_total / cur_px
    dca_new_cost = (cost_amt + dca_5_total) / dca_new_shares if dca_new_shares > 0 else avg_cost

    # Plan 2: Rebound trim / fund conversion using >=7-day penalty-free shares
    rebound1_px = round(cur_px * 1.10, 4)
    rebound2_px = round(cur_px * 1.20, 4)
    if all_locked:
        unlock_hint = (
            f"（预计 {unlock_date} / 约 {unlock_days} 天后免罚）"
            if unlock_date
            else (f"（约 {unlock_days} 天后免罚）" if unlock_days > 0 else "")
        )
        plan2_steps = (
            f"当前全部 {shares:g} 份均未满 7 天{unlock_hint}，此时赎回/转换将触发 1.5% 惩罚性赎回费，严禁盲目割肉；"
            f"待满 7 天后，若净值反弹至 {rebound1_px}（+10%）/ {rebound2_px}（+20%），"
            "分两批各转换 25% 份额至同公司宽基、红利或短债基金（省赎回在途时间与二次申购费）。"
        )
    elif partial_locked:
        trim_sh = round(min(free_sh * 0.5, shares * 0.25), 2)
        reclaimed = round(trim_sh * rebound1_px + trim_sh * rebound2_px, 2)
        lock_note = f"其余 {locked_sh:g} 份未满 7 天（预计 {unlock_date} 解锁）切勿提前赎回" if unlock_date else f"其余 {locked_sh:g} 份未满 7 天切勿提前赎回"
        plan2_steps = (
            f"当前已满 7 天免罚份额为 {free_sh:g} 份：设反弹至 {rebound1_px}（+10%）和 {rebound2_px}（+20%）"
            f"分两批各减仓/转换 {trim_sh:g} 份（约 ¥{reclaimed:.0f}），优先使用同公司「基金转换」转入稳健宽基或债基；"
            f"{lock_note}。"
        )
    else:
        trim_sh = round(shares * 0.25, 2)
        reclaimed = round(trim_sh * rebound1_px + trim_sh * rebound2_px, 2)
        plan2_steps = (
            f"当前份额已满 7 天免惩罚费：设两档反弹减仓，净值涨至 {rebound1_px}（+10%）减/转 {trim_sh:g} 份，"
            f"涨至 {rebound2_px}（+20%）再减/转 {trim_sh:g} 份（合计约 ¥{reclaimed:.0f}），"
            "优先走同基金公司「基金转换」切入宽基/红利/债基，T+1 确认且省去赎回再买在途损耗。"
        )

    # Plan 3: Wide-band swing (>=10% wave, strictly on >=7-day shares)
    usable_swing_sh = free_sh if (lock_info["has_lots"] and free_sh > 0) else shares
    swing_sh = round(min(usable_swing_sh, shares * 0.35), 2)
    # Net ~9.5% after typical ~0.5% round-trip subscription/redemption friction
    net_gain_per_wave = round(swing_sh * cur_px * 0.095, 2)
    cost_drop_per_wave = round(net_gain_per_wave / shares, 4) if shares > 0 else 0.0
    waves_needed = int(round((avg_cost - cur_px) / cost_drop_per_wave)) if cost_drop_per_wave > 0 else 0
    if all_locked or swing_sh <= 0:
        plan3_steps = (
            "场外基金无法盘中做 T 且按收盘未知价成交，5% 小波段易被申赎费与滑点吞噬；"
            "待持有满 7 天后，再以约 35% 份额做 ≥10% 的大波段高抛低吸（15:00 前提交赎回/申购），严守 7 天免罚红线。"
        )
    else:
        plan3_steps = (
            f"场外基金不可盘中做 T，应拉宽至 ≥10% 大波段：仅用已满 7 天的约 {swing_sh:g} 份（≤35%仓位）逢大涨高抛、回落低吸；"
            f"扣除约 0.5% 往返费率后，每完成 1 次大波段约降本 ¥{net_gain_per_wave:.0f}（单位净值成本降 {cost_drop_per_wave:.4f}，"
            f"完全靠波段约需 {waves_needed} 次），务必在交易日 15:00 前操作且切忌不满 7 天卖出。"
        )

    # Plan 4: Fund health check & defense line
    guard_px = round(cur_px * 0.85, 4)

    return [
        {
            "key": "fund_smart_dca",
            "title": "方案一：低位阶梯定投 / 跌加涨减（替代短线做 T）",
            "fit": "适合看好长期逻辑、能按周/双周持续投入的基金持仓",
            "recommended": verdict in ("staged_add", "wait_observe"),
            "steps": (
                f"将补仓资金拆为 5 笔（每笔约 ¥{dca_tranche:.0f}），按周/双周或净值每再跌 5% 申购 1 笔；"
                f"若低位完成 5 笔定投（累计 ¥{dca_5_total:.0f}），可将平均成本从 {avg_cost:.4f} 摊薄至约 {dca_new_cost:.4f}。"
                "建议交易日 15:00 前结合盘中估值下单，估值分位 <30% 时可加倍定投。"
            ),
        },
        {
            "key": "fund_rebound_convert",
            "title": "方案二：满 7 天份额反弹减仓 / 基金转换（免惩罚费换血）",
            "fit": "适合高位被套、深套或想切换赛道/降低波动的基金持仓",
            "recommended": verdict in ("avoid_add", "deep_caution"),
            "steps": plan2_steps,
        },
        {
            "key": "fund_wide_swing",
            "title": "方案三：宽波段高抛低吸（≥10% 振幅，严守 7 天红线）",
            "fit": "适合不想追加总资金、标的属于高波动行业/主题基且已满 7 天",
            "recommended": verdict == "deep_caution" and not all_locked,
            "steps": plan3_steps,
        },
        {
            "key": "fund_guard_check",
            "title": "方案四：基金体检 + 重设防线（避开 7 天惩罚期）",
            "fit": "深套时先核查基金本身是否失效，再决定守还是换",
            "recommended": loss_abs >= 15.0,
            "steps": (
                f"先区分类型体检：指数基看跟踪指数估值与景气度，主动基核查是否更换基金经理、风格漂移或近 1 年持续跑输基准；"
                f"同时以现净值下方 -15%（约 {guard_px}）设新底线，若跌破且基本面恶化，待满 7 天后在 15:00 前果断减半或转换。"
            ),
        },
    ]


def _build_overseas_recovery_plans(
    *,
    market: str,
    shares: float,
    avg_cost: float,
    cur_px: float,
    loss_abs: float,
    verdict: str,
) -> list[dict]:
    """Build 4 quantified recovery plans tailored to US/HK T+0 & no-price-limit rules."""
    t_shares = round(shares * 0.4, 2)
    swing_gain_per_t = round(t_shares * cur_px * 0.06, 2)
    cost_drop_per_t = round(swing_gain_per_t / shares, 4) if shares > 0 else 0.0
    t_count_needed = int(round((avg_cost - cur_px) / cost_drop_per_t)) if cost_drop_per_t > 0 else 0

    rebound1_px = round(cur_px * 1.10, 3)
    rebound2_px = round(cur_px * 1.20, 3)
    trim_shares = round(shares * 0.25, 2)
    reclaimed_cash = round(trim_shares * rebound1_px + trim_shares * rebound2_px, 2)
    guard_px = round(cur_px * 0.88, 3)
    hk_lot_note = "（港股请按该标的每手股数对齐）" if market == "hk" else ""

    return [
        {
            "key": "overseas_t0_swing",
            "title": "方案一：T+0 波段降本（无需强留底仓）",
            "fit": "适合港美股高波动标的，利用 T+0 机制日内或短波段降成本",
            "recommended": verdict in ("avoid_add", "deep_caution"),
            "steps": (
                f"港美股支持 T+0 回转交易，可用约 {t_shares:g} 股（40%仓位）{hk_lot_note}做 6% 价差波段；"
                f"每成功做 1 次约降本 {swing_gain_per_t:.0f}（每股降 {cost_drop_per_t:.3f}），"
                f"做 5 次可把成本降至 {max(cur_px, avg_cost - cost_drop_per_t * 5):.3f}（完全靠波段约需 {t_count_needed} 次）。"
            ),
        },
        {
            "key": "rebound_switch",
            "title": "方案二：反弹分批减仓 + 换仓稳健 ETF（止血换血）",
            "fit": "适合深套或偏高位被套、不愿死磕单只个股的情况",
            "recommended": verdict in ("avoid_add", "deep_caution"),
            "steps": (
                f"设两档反弹减仓：涨至 {rebound1_px}（+10%）减 {trim_shares:g} 股，涨至 {rebound2_px}（+20%）再减 {trim_shares:g} 股{hk_lot_note}，"
                f"预计回笼约 {reclaimed_cash:.0f} 转入宽基/红利/黄金 ETF，用组合收益覆盖单标的亏损。"
            ),
        },
        {
            "key": "staged_avg",
            "title": "方案三：严格条件左侧分批补仓（控仓摊薄）",
            "fit": "仅适合财报/基本面无硬伤且价格回落至低分位/超卖区时",
            "recommended": verdict == "staged_add",
            "steps": (
                "前置条件：等近 5 年分位 < 30% 或 RSI < 30 企稳后再分 2–3 批介入（每再跌 6%–10% 补一笔），"
                "单次补仓不超过原投入的 25%–50%，财报发布前严禁重仓博弈。"
            ),
        },
        {
            "key": "overseas_hard_stop",
            "title": "方案四：严格硬止损防线（无涨跌停保护）",
            "fit": "港美股无单日涨跌幅限制，必须用条件止损单防范跳空深跌",
            "recommended": loss_abs >= 12.0 or verdict == "avoid_add",
            "steps": (
                f"港美股缺乏涨跌停缓冲，建议以现价 {cur_px} 下方 -12%（约 {guard_px}）或关键支撑位在券商端挂条件止损单，"
                "跌破则果断减半或离场，避免业绩雷/流动性冲击导致本金大幅回撤。"
            ),
        },
    ]


_PLAN_SHORT_TITLES: dict[str, str] = {
    "fund_smart_dca": "低位阶梯定投",
    "fund_rebound_convert": "满7天反弹转换",
    "fund_wide_swing": "满7天宽波段降本",
    "fund_guard_check": "基金体检+守7天防线",
    "overseas_t0_swing": "T+0 波段降本",
    "overseas_hard_stop": "挂条件硬止损防线",
    "swing_t": "底仓波段做 T",
    "rebound_switch": "反弹分批换仓",
    "staged_avg": "低位左侧分批补仓",
    "new_guard": "重设止损防线",
}


def _select_best_recovery_plan(
    *,
    strategy_profile: str,
    recovery_plans: list[dict],
    loss_abs: float,
    breakeven_pct: float,
    is_high: bool,
    is_low: bool,
    lock_info: dict | None = None,
) -> tuple[dict, list[dict]]:
    """Select the single optimal recovery plan for the current losing holding and order plans accordingly."""
    by_key = {p["key"]: p for p in recovery_plans}

    if strategy_profile == "fund":
        all_locked = bool(lock_info and lock_info.get("all_locked"))
        if all_locked:
            if is_low:
                best_key = "fund_smart_dca"
                why_best = "当前全部份额未满 7 天（强卖将亏 1.5% 惩罚费），且净值处于低位区间，最优解是不割肉、改用小额阶梯定投摊薄成本。"
            else:
                best_key = "fund_guard_check"
                why_best = "当前全部份额未满 7 天，此时赎回/转换将白亏 1.5% 惩罚费；最优解是先按兵不动完成基金体检，设好满 7 天后的防线与转换预案。"
        elif is_high:
            best_key = "fund_rebound_convert"
            why_best = "当前净值仍处相对高位区间，越跌越买风险高；最优解是利用已满 7 天免罚份额逢反弹分批做基金转换，止血换血。"
        elif loss_abs >= 30.0:
            best_key = "fund_rebound_convert"
            why_best = f"当前属重度深套（原地回本需涨 +{breakeven_pct:.1f}%），单靠补仓资金占用极大；最优解是先体检，利用满 7 天份额逢反弹分批转换至稳健标的。"
        elif is_low and loss_abs >= 5.0:
            best_key = "fund_smart_dca"
            why_best = "当前处于相对低位/超卖区且公募基金无整手限制，最优解是低位阶梯定投（跌加涨减），用最高资金效率摊薄单位净值成本。"
        elif loss_abs >= 15.0:
            best_key = "fund_wide_swing"
            why_best = "当前属深度浮亏但尚未到极端低吸区，盲目追加总资金性价比低；最优解是用已满 7 天份额做 ≥10% 宽波段高抛低吸降本。"
        else:
            best_key = "fund_smart_dca"
            why_best = "当前属轻度/中度回撤且未到极端区间，无需恐慌割肉；最优解是保持小额定投或在回调至低分位时分批申购。"
    elif strategy_profile == "overseas":
        if is_high:
            best_key = "rebound_switch"
            why_best = "当前价格仍处相对高位，港美股无涨跌停保护；最优解是逢反弹分批减仓换入稳健 ETF，并同步挂好条件止损单。"
        elif loss_abs >= 25.0:
            best_key = "overseas_hard_stop"
            why_best = f"港美股无单日涨跌幅限制且已深度浮亏（回本需涨 +{breakeven_pct:.1f}%），最优解是先挂券商条件硬止损守住底线，再伺机反弹换仓。"
        elif is_low and loss_abs >= 5.0:
            best_key = "staged_avg"
            why_best = "当前处于相对低位/超卖区，最优解是严控仓位左侧分批补仓，待企稳后快速拉低持仓成本。"
        else:
            best_key = "overseas_t0_swing"
            why_best = "当前尚未到极端低吸区且不想盲目追加总资金，最优解是利用港美股 T+0 机制做波段降本。"
    else:
        if is_high:
            best_key = "rebound_switch"
            why_best = "当前仍处相对高位区间，盲目补仓易放大亏损；最优解是逢反弹分批减仓并换入宽基/红利/黄金等稳健资产。"
        elif loss_abs >= 30.0:
            best_key = "rebound_switch"
            why_best = f"当前属重度深套（回本需涨 +{breakeven_pct:.1f}%），靠补仓摊薄资金效率极低；最优解是逢反弹分批减仓换血，用组合收益覆盖单标的亏损。"
        elif is_low and loss_abs >= 5.0:
            best_key = "staged_avg"
            why_best = "当前处于低分位/超卖区间，最优解是按严格条件左侧分批补仓（每跌 5%–8% 补一笔），以最小资金最快拉低成本。"
        else:
            best_key = "swing_t"
            why_best = "当前未到极端低吸区、不建议盲目追加总资金；最优解是保留底仓做 5% 价差波段做 T，在不增加总投入的前提下逐步降本。"

    chosen = by_key.get(best_key) or recovery_plans[0]
    ordered_plans: list[dict] = []
    for p in recovery_plans:
        is_best = p["key"] == chosen["key"]
        item = {**p, "is_best": is_best, "recommended": is_best or bool(p.get("recommended"))}
        if is_best:
            ordered_plans.insert(0, item)
        else:
            ordered_plans.append(item)

    best_plan = {
        "key": chosen["key"],
        "title": chosen["title"],
        "short_title": _PLAN_SHORT_TITLES.get(chosen["key"], chosen["title"]),
        "why_best": why_best,
        "steps": chosen["steps"],
    }
    return best_plan, ordered_plans


def diagnose_losing_holding(
    holding: dict,
    percentile: float | None = None,
    snap: dict | None = None,
) -> dict | None:
    """Diagnose a losing holding: breakeven math, market-aware verdict, presets, and 4 recovery plans."""
    snap = snap or {}
    pnl_pct = holding.get("pnl_pct")
    last_price = holding.get("last_price")
    avg_cost = float(holding.get("avg_cost") or 0)
    shares = float(holding.get("shares") or 0)
    cost_amt = float(holding.get("cost_amount") or 0)

    if pnl_pct is None or last_price is None or avg_cost <= 0 or shares <= 0 or float(last_price) <= 0:
        return None
    if pnl_pct >= 0:
        return None

    mkt = str(holding.get("market") or "cn").lower()
    is_fund = mkt == "fund"
    is_overseas = mkt in ("us", "hk")
    is_exchange = mkt == "cn"

    if is_fund:
        strategy_profile = "fund"
        profile_label = "场外公募基金规则（未知价 / T+1 / 7天红线）"
    elif is_overseas:
        strategy_profile = "overseas"
        profile_label = "港美股规则（T+0 / 无涨跌停）"
    elif is_exchange:
        strategy_profile = "cn"
        profile_label = "A股 / 场内ETF规则（100份整手 / T+1）"
    else:
        strategy_profile = "other"
        profile_label = "通用标的规则"

    cur_px = float(last_price)
    loss_abs = abs(float(pnl_pct))
    breakeven_pct = round((avg_cost / cur_px - 1.0) * 100.0, 2)
    rsi = snap.get("rsi14")
    trend = snap.get("trend")
    lock_info = _extract_fund_lock_info(holding) if is_fund else None

    if loss_abs >= 30.0:
        severity = "重度深套"
    elif loss_abs >= 15.0:
        severity = "深度浮亏"
    elif loss_abs >= 5.0:
        severity = "中度浮亏"
    else:
        severity = "轻度回撤"

    reasons: list[str] = [f"当前浮亏 -{loss_abs:.2f}%，原地回本需上涨 +{breakeven_pct:.2f}%"]
    if percentile is not None:
        reasons.append(f"近5年价格分位 {percentile:.1f}%")
    if rsi is not None:
        reasons.append(f"RSI14={rsi:.1f}")
    if trend:
        reasons.append(f"趋势：{trend}")
    if is_fund and lock_info is not None:
        if lock_info["all_locked"]:
            u_hint = f"，预计 {lock_info['next_unlock_date']} 起免罚" if lock_info["next_unlock_date"] else ""
            reasons.append(f"全部份额未满7天（赎回收1.5%惩罚费{u_hint}）")
        elif lock_info["partial_locked"]:
            reasons.append(f"免罚可赎 {lock_info['free_shares']:g} 份 / 未满7天 {lock_info['locked_shares']:g} 份")
        elif lock_info["has_lots"] and lock_info["free_shares"] > 0:
            reasons.append(f"全部 {lock_info['free_shares']:g} 份已满7天（免惩罚费）")

    profile = classify_holding_profile(holding, snap)
    is_defensive = profile["style"] == "defensive_dividend"
    dd_52w = snap.get("drawdown_52w")
    ma250_dev = snap.get("ma250_dev")
    deep_from_52w = (
        (dd_52w is not None and float(dd_52w) <= -25.0)
        or (ma250_dev is not None and float(ma250_dev) <= -15.0)
    )

    if deep_from_52w:
        is_high = False
    elif is_defensive:
        is_high = (ma250_dev is not None and float(ma250_dev) >= 20.0) or (rsi is not None and rsi >= 68)
    else:
        is_high = (percentile is not None and percentile >= 65) or (rsi is not None and rsi >= 60)
    is_low = (
        (percentile is not None and percentile <= 30)
        or (rsi is not None and rsi <= 35)
        or (
            dd_52w is not None
            and float(dd_52w) <= -30.0
            and rsi is not None
            and rsi <= 40
        )
    )

    if is_high:
        verdict = "avoid_add"
        verdict_label = "🚫 偏高位被套：不建议盲目补仓"
        tone = "warn"
        if is_fund:
            suggestion = "当前净值仍处相对高位区间，盲目加仓容易放大回撤；建议先暂停手动补仓，待满 7 天后逢反弹减仓/转换，或等回调至低分位再开启定投。"
        else:
            suggestion = "当前价格仍处相对高位区间，盲目补仓容易放大亏损；建议严格遵守止损线，或等待回调至低分位/超卖区再评估。"
    elif loss_abs >= 25.0:
        verdict = "deep_caution"
        verdict_label = "⚠️ 深度浮亏：先查逻辑再定去留"
        tone = "warn"
        if is_fund:
            suggestion = f"回本需涨 +{breakeven_pct:.1f}%，单纯一次性重仓补仓资金占用极大。建议先核查跟踪指数估值或基金经理是否跑输基准，优先用低位小额定投摊薄，或待满 7 天后逢反弹分批基金转换。"
        else:
            suggestion = f"回本需涨 +{breakeven_pct:.1f}%，单纯靠补仓解套资金占用极大。建议先确认标的/行业未发生基本面恶化，必要时逢反弹分批换仓。"
    elif is_low and loss_abs >= 5.0:
        verdict = "staged_add"
        verdict_label = "🟢 低位超卖：可考虑分批定投/申购摊薄" if is_fund else "🟢 低位超卖：可考虑分批补仓摊薄"
        tone = "good"
        if is_fund:
            suggestion = "当前处于相对低位/超卖区，适合将计划资金拆为 3–5 笔阶梯定投或每跌 5% 申购一笔（15:00 前下单），切忌单次重仓梭哈。"
        else:
            suggestion = "当前处于相对低位/超卖区，可将计划补仓资金拆为 2–3 批（如每再跌 5% 补一笔），同时控制单标的仓位上限。"
    else:
        verdict = "wait_observe"
        verdict_label = "⏸️ 暂缓补仓：继续观察信号"
        tone = "neutral"
        if is_fund:
            suggestion = "浮亏幅度或估值分位尚未到极端低吸区，建议保持小额定投或暂缓手动加仓，避免不满 7 天频繁申赎产生高额费率损耗。"
        else:
            suggestion = "浮亏幅度或估值分位尚未到极端低吸区，建议耐心等待更明确的超卖信号，或按既定止损线管理风险。"

    presets: list[dict] = []
    for label, ratio in (("轻仓补 25%", 0.25), ("中仓补 50%", 0.50), ("等额补 100%", 1.00)):
        amt = round(cost_amt * ratio, 2)
        if amt <= 0:
            continue
        try:
            sim = simulate_averaging_down(
                shares=shares,
                avg_cost=avg_cost,
                current_price=cur_px,
                market=mkt,
                add_amount=amt,
            )
            presets.append({"label": label, **sim})
        except ValueError:
            continue

    if is_fund and lock_info is not None:
        recovery_plans = _build_fund_recovery_plans(
            shares=shares,
            avg_cost=avg_cost,
            cur_px=cur_px,
            cost_amt=cost_amt,
            loss_abs=loss_abs,
            verdict=verdict,
            lock_info=lock_info,
        )
    elif is_overseas:
        recovery_plans = _build_overseas_recovery_plans(
            market=mkt,
            shares=shares,
            avg_cost=avg_cost,
            cur_px=cur_px,
            loss_abs=loss_abs,
            verdict=verdict,
        )
    else:
        # Quantified recovery strategies tailored to CN A-share / exchange ETF
        t_shares = (
            float(max(100, int((shares * 0.4) // 100) * 100))
            if is_exchange and shares >= 200
            else round(shares * 0.4, 2)
        )
        swing_gain_per_t = round(t_shares * cur_px * 0.05, 2)
        cost_drop_per_t = round(swing_gain_per_t / shares, 4) if shares > 0 else 0.0
        t_count_needed = int(round((avg_cost - cur_px) / cost_drop_per_t)) if cost_drop_per_t > 0 else 0

        rebound1_px = round(cur_px * 1.10, 3)
        rebound2_px = round(cur_px * 1.20, 3)
        trim_shares = (
            float(max(100, int((shares * 0.25) // 100) * 100))
            if is_exchange and shares >= 400
            else round(shares * 0.25, 2)
        )
        reclaimed_cash = round(trim_shares * rebound1_px + trim_shares * rebound2_px, 2)
        guard_px = round(cur_px * 0.85, 3)

        recovery_plans = [
            {
                "key": "swing_t",
                "title": "方案一：底仓波段做 T 降本（不追加总资金）",
                "fit": "适合不想继续加钱、标的波动较大的情况",
                "recommended": verdict in ("avoid_add", "deep_caution"),
                "steps": (
                    f"保留底仓，仅用约 {t_shares:g} 份（约40%仓位）做 5% 价差高抛低吸；"
                    f"每成功做 1 次约降本 ¥{swing_gain_per_t:.0f}（每股降 {cost_drop_per_t:.3f}），"
                    f"做 5 次可把成本降至 {max(cur_px, avg_cost - cost_drop_per_t * 5):.3f}（完全靠做 T 约需 {t_count_needed} 次）。"
                ),
            },
            {
                "key": "rebound_switch",
                "title": "方案二：反弹分批减仓 + 换仓稳健资产（止血换血）",
                "fit": "适合深套或偏高位被套、不愿死磕单只个股的情况",
                "recommended": verdict in ("avoid_add", "deep_caution"),
                "steps": (
                    f"设两档反弹减仓：涨至 {rebound1_px}（+10%）减 {trim_shares:g} 份，涨至 {rebound2_px}（+20%）再减 {trim_shares:g} 份，"
                    f"预计回笼约 ¥{reclaimed_cash:.0f} 转入宽基/红利/黄金 ETF，用组合收益覆盖单标的亏损。"
                ),
            },
            {
                "key": "staged_avg",
                "title": "方案三：严格条件左侧分批补仓（控仓摊薄）",
                "fit": "仅适合基本面无硬伤且价格回落至低分位/超卖区时",
                "recommended": verdict == "staged_add",
                "steps": (
                    "前置条件：等近 5 年分位 < 30% 或 RSI < 30 企稳后再分 2–3 批介入（每再跌 5%–8% 补一笔），"
                    "单次补仓不超过原投入的 25%–50%，严禁高位一次性重仓梭哈。"
                ),
            },
            {
                "key": "new_guard",
                "title": "方案四：重设新防线（防二次深跌）",
                "fit": "原止损线已失效时必须建立新风控锚点",
                "recommended": loss_abs >= 15.0,
                "steps": (
                    f"以现价 {cur_px} 下方 -15%（约 {guard_px}）或近期关键支撑位设为新底线，"
                    "跌破则果断减半仓，避免从深套演变为永久性本金损失。"
                ),
            },
        ]

    best_plan, ordered_plans = _select_best_recovery_plan(
        strategy_profile=strategy_profile,
        recovery_plans=recovery_plans,
        loss_abs=loss_abs,
        breakeven_pct=breakeven_pct,
        is_high=is_high,
        is_low=is_low,
        lock_info=lock_info,
    )

    return {
        "strategy_profile": strategy_profile,
        "profile_label": profile_label,
        "loss_pct": round(float(pnl_pct), 2),
        "loss_amount": holding.get("pnl_amount"),
        "breakeven_gain_pct": breakeven_pct,
        "severity": severity,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "tone": tone,
        "suggestion": suggestion,
        "reasons": reasons,
        "presets": presets,
        "best_plan": best_plan,
        "recovery_plans": ordered_plans,
        "risk_profile": profile,
    }


def build_recovery_plan_state(
    holding: dict,
    plan_key: str,
    *,
    percentile: float | None = None,
    snap: dict | None = None,
    adopted_date: str | None = None,
) -> dict:
    """Create a persistable recovery plan with concrete buy/sell/stop price milestones."""
    from datetime import date as _date

    shares = float(holding.get("shares") or 0)
    avg_cost = float(holding.get("avg_cost") or 0)
    cur_px = float(holding.get("last_price") or avg_cost or 0)
    cost_amt = float(holding.get("cost_amount") or round(shares * avg_cost, 2))
    if shares <= 0 or avg_cost <= 0 or cur_px <= 0:
        raise ValueError("持仓份额、成本价或现价无效，无法创建回本计划")

    mkt = str(holding.get("market") or "cn").lower()
    is_fund = mkt == "fund"
    is_exchange = mkt == "cn"
    is_overseas = mkt in ("us", "hk")
    px_digits = 4 if is_fund else 3

    diag = diagnose_losing_holding(holding, percentile, snap)
    plan_meta = None
    if diag:
        plan_meta = next((p for p in diag["recovery_plans"] if p["key"] == plan_key), None)
    if plan_meta is None:
        raise ValueError(f"未找到对应的回本策略方案：{plan_key}")

    strategy_profile = diag["strategy_profile"] if diag else ("fund" if is_fund else "overseas" if is_overseas else "cn")
    initial_loss_pct = round((cur_px / avg_cost - 1.0) * 100.0, 2)
    lock_info = _extract_fund_lock_info(holding) if is_fund else None

    def _round_lot(raw_sh: float) -> float:
        if is_exchange and shares >= 200:
            return float(max(100, int(raw_sh // 100) * 100))
        return round(raw_sh, 2)

    steps: list[dict] = []
    if plan_key == "fund_smart_dca":
        steps = [
            {
                "id": "s1",
                "label": "第1笔低位定投（-5%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.95, px_digits),
                "amount": max(100.0, round(cost_amt * 0.15, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "第2笔加码定投（-10%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.90, px_digits),
                "amount": max(100.0, round(cost_amt * 0.20, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s3",
                "label": "第3笔深跌定投（-15%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.85, px_digits),
                "amount": max(100.0, round(cost_amt * 0.25, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key == "fund_rebound_convert":
        free_sh = lock_info["free_shares"] if lock_info and lock_info["partial_locked"] else shares
        trim_sh = round(min(free_sh * 0.5, shares * 0.25), 2) if free_sh > 0 else round(shares * 0.25, 2)
        steps = [
            {
                "id": "s1",
                "label": "第一档反弹减仓/转换（+10%）",
                "action": "convert",
                "direction": "gte",
                "target_price": round(cur_px * 1.10, px_digits),
                "amount": None,
                "shares": trim_sh,
                "require_7d_free": True,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "第二档反弹减仓/转换（+20%）",
                "action": "convert",
                "direction": "gte",
                "target_price": round(cur_px * 1.20, px_digits),
                "amount": None,
                "shares": trim_sh,
                "require_7d_free": True,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key == "fund_wide_swing":
        usable_sh = lock_info["free_shares"] if (lock_info and lock_info["has_lots"] and lock_info["free_shares"] > 0) else shares
        swing_sh = round(min(usable_sh, shares * 0.35), 2)
        steps = [
            {
                "id": "s1",
                "label": "宽波段高抛卖点（+10%）",
                "action": "sell",
                "direction": "gte",
                "target_price": round(cur_px * 1.10, px_digits),
                "amount": None,
                "shares": swing_sh,
                "require_7d_free": True,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "宽波段低吸接回（-8%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.92, px_digits),
                "amount": max(100.0, round(swing_sh * cur_px * 0.92, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key == "fund_guard_check":
        steps = [
            {
                "id": "s1",
                "label": "基金风控底线（-15%）",
                "action": "stop",
                "direction": "lte",
                "target_price": round(cur_px * 0.85, px_digits),
                "amount": None,
                "shares": round(shares * 0.5, 2),
                "require_7d_free": True,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "反弹减负转换点（+10%）",
                "action": "convert",
                "direction": "gte",
                "target_price": round(cur_px * 1.10, px_digits),
                "amount": None,
                "shares": round(shares * 0.25, 2),
                "require_7d_free": True,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key in ("swing_t", "overseas_t0_swing"):
        delta = 0.06 if plan_key == "overseas_t0_swing" else 0.05
        pct_lbl = "6%" if plan_key == "overseas_t0_swing" else "5%"
        t_sh = _round_lot(shares * 0.4)
        steps = [
            {
                "id": "s1",
                "label": f"波段高抛卖点（+{pct_lbl}）",
                "action": "sell",
                "direction": "gte",
                "target_price": round(cur_px * (1.0 + delta), px_digits),
                "amount": None,
                "shares": t_sh,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": f"波段低吸买点（-{pct_lbl}）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * (1.0 - delta), px_digits),
                "amount": None,
                "shares": t_sh,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key == "rebound_switch":
        trim_sh = _round_lot(shares * 0.25)
        steps = [
            {
                "id": "s1",
                "label": "第一档反弹减仓（+10%）",
                "action": "sell",
                "direction": "gte",
                "target_price": round(cur_px * 1.10, px_digits),
                "amount": None,
                "shares": trim_sh,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "第二档反弹减仓（+20%）",
                "action": "sell",
                "direction": "gte",
                "target_price": round(cur_px * 1.20, px_digits),
                "amount": None,
                "shares": trim_sh,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key == "staged_avg":
        steps = [
            {
                "id": "s1",
                "label": "第1批左侧补仓（-6%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.94, px_digits),
                "amount": max(100.0, round(cost_amt * 0.25, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
            {
                "id": "s2",
                "label": "第2批左侧补仓（-12%）",
                "action": "buy",
                "direction": "lte",
                "target_price": round(cur_px * 0.88, px_digits),
                "amount": max(100.0, round(cost_amt * 0.35, 0)),
                "shares": None,
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]
    elif plan_key in ("new_guard", "overseas_hard_stop"):
        drop = 0.12 if plan_key == "overseas_hard_stop" else 0.15
        pct_lbl = "-12%" if plan_key == "overseas_hard_stop" else "-15%"
        steps = [
            {
                "id": "s1",
                "label": f"新止损防线（{pct_lbl}）",
                "action": "stop",
                "direction": "lte",
                "target_price": round(cur_px * (1.0 - drop), px_digits),
                "amount": None,
                "shares": _round_lot(shares * 0.5),
                "require_7d_free": False,
                "done": False,
                "done_at": None,
            },
        ]

    return {
        "plan_key": plan_key,
        "title": plan_meta["title"],
        "short_title": _PLAN_SHORT_TITLES.get(plan_key, plan_meta["title"]),
        "strategy_profile": strategy_profile,
        "adopted_at": adopted_date or _date.today().isoformat(),
        "anchor_price": round(cur_px, px_digits),
        "initial_avg_cost": round(avg_cost, px_digits),
        "initial_loss_pct": initial_loss_pct,
        "steps": steps,
    }


def evaluate_recovery_plan(holding: dict) -> dict | None:
    """Evaluate real-time progress and milestone triggers for a holding's adopted recovery plan."""
    plan = holding.get("recovery_plan")
    if not isinstance(plan, dict) or not plan.get("plan_key"):
        return None

    last_price = holding.get("last_price")
    cur_px = float(last_price) if last_price is not None and float(last_price) > 0 else None
    pnl_pct = holding.get("pnl_pct")
    mkt = str(holding.get("market") or "cn").lower()
    is_fund = mkt == "fund"
    lock_info = _extract_fund_lock_info(holding) if is_fund else None
    all_locked = bool(lock_info and lock_info.get("all_locked"))

    recovered = pnl_pct is not None and float(pnl_pct) >= 0.0
    raw_steps = plan.get("steps") or []
    total_steps = len(raw_steps)
    done_steps = sum(1 for s in raw_steps if s.get("done"))
    steps_pct = round(done_steps / total_steps * 100.0, 1) if total_steps > 0 else 0.0

    init_loss = float(plan.get("initial_loss_pct") or 0.0)
    if recovered:
        breakeven_progress_pct = 100.0
    elif pnl_pct is not None and init_loss < 0:
        breakeven_progress_pct = round(
            max(0.0, min(99.0, (1.0 - abs(float(pnl_pct)) / abs(init_loss)) * 100.0)),
            1,
        )
    else:
        breakeven_progress_pct = 0.0

    evaluated_steps: list[dict] = []
    triggered_steps: list[dict] = []
    blocked_steps: list[dict] = []
    pending_steps: list[dict] = []

    for s in raw_steps:
        tgt = float(s.get("target_price") or 0)
        direction = str(s.get("direction") or "lte")
        done = bool(s.get("done"))
        dist_pct = round((tgt / cur_px - 1.0) * 100.0, 2) if (cur_px and tgt > 0) else None
        hit = False
        if not done and cur_px is not None and tgt > 0:
            hit = (cur_px <= tgt) if direction == "lte" else (cur_px >= tgt)
        blocked_7d = bool(hit and s.get("require_7d_free") and is_fund and all_locked)

        item = {
            **s,
            "distance_pct": dist_pct,
            "triggered": hit and not blocked_7d,
            "blocked_7d": blocked_7d,
        }
        evaluated_steps.append(item)
        if not done:
            pending_steps.append(item)
            if item["triggered"]:
                triggered_steps.append(item)
            elif blocked_7d:
                blocked_steps.append(item)

    next_step = None
    if pending_steps:
        next_step = min(
            pending_steps,
            key=lambda x: abs(x["distance_pct"]) if x["distance_pct"] is not None else 9999.0,
        )

    if recovered:
        status = "recovered"
        summary = f"🎉 已回本！原计划「{plan.get('short_title')}」达成"
    elif triggered_steps:
        status = "triggered"
        first = triggered_steps[0]
        op = "≤" if first.get("direction") == "lte" else "≥"
        summary = f"🔔 到达关键点：{first['label']}（目标 {op}{first['target_price']}）"
    elif blocked_steps:
        status = "blocked_7d"
        first = blocked_steps[0]
        unlock = (lock_info or {}).get("next_unlock_date")
        u_txt = f"（预计 {unlock} 解锁）" if unlock else ""
        summary = f"⏳ 已到「{first['label']}」但未满7天{u_txt}，暂缓卖出免罚"
    elif next_step and next_step.get("distance_pct") is not None:
        status = "tracking"
        d = next_step["distance_pct"]
        sign = "+" if d > 0 else ""
        summary = f"距「{next_step['label']} {next_step['target_price']}」还差 {sign}{d:.1f}%"
    else:
        status = "tracking"
        summary = f"已完成 {done_steps}/{total_steps} 步，持续监控中"

    return {
        "plan_key": plan.get("plan_key"),
        "short_title": plan.get("short_title"),
        "status": status,
        "recovered": recovered,
        "done_steps": done_steps,
        "total_steps": total_steps,
        "steps_pct": steps_pct,
        "breakeven_progress_pct": breakeven_progress_pct,
        "summary": summary,
        "triggered_steps": triggered_steps,
        "blocked_steps": blocked_steps,
        "next_step": next_step,
        "steps": evaluated_steps,
    }


def enrich_intraday_snapshot(snap: dict, quote, bars: list | None = None) -> dict:
    """Attach intraday OHLC/VWAP and classic Pivot S1/R1 levels to an indicator snapshot."""
    out = dict(snap or {})
    if quote is None or str(getattr(quote, "market", "")).lower() not in ("cn", "hk", "us"):
        return out

    # Classic Pivot levels from the previous completed daily bar
    if bars:
        prev_bar = None
        q_date = getattr(quote, "date", None)
        if q_date and bars[-1].date == q_date:
            if len(bars) >= 2:
                prev_bar = bars[-2]
        else:
            prev_bar = bars[-1]
        if prev_bar and prev_bar.high > 0 and prev_bar.low > 0 and prev_bar.close > 0:
            p = (prev_bar.high + prev_bar.low + prev_bar.close) / 3.0
            s1 = 2.0 * p - prev_bar.high
            r1 = 2.0 * p - prev_bar.low
            out["pivot_p"] = round(p, 3)
            out["pivot_s1"] = round(s1, 3)
            out["pivot_r1"] = round(r1, 3)
            out["prev_high"] = round(prev_bar.high, 3)
            out["prev_low"] = round(prev_bar.low, 3)

    for attr, key in (
        ("day_open", "intraday_open"),
        ("day_high", "intraday_high"),
        ("day_low", "intraday_low"),
        ("prev_close", "intraday_prev_close"),
        ("vwap", "intraday_vwap"),
        ("date", "intraday_date"),
    ):
        val = getattr(quote, attr, None)
        if val is not None:
            out[key] = val
    return out


def evaluate_intraday_t(
    *,
    market: str,
    last_price: float | None,
    change_pct: float | None = None,
    snap: dict | None = None,
    has_position: bool = False,
    shares: float = 0.0,
    now_dt=None,
    open_t_trades: list[dict] | None = None,
    recent_t_trades: list[dict] | None = None,
    t_summary: dict | None = None,
    recent_txns: list[dict] | None = None,
) -> dict | None:
    """Evaluate intraday T+0 trading suitability, dynamic VWAP/Pivot levels, and live buy/sell timing.

    Applies only to exchange-traded stocks/ETFs (``cn``, ``hk``, ``us``); returns ``None`` for funds/fx/commodities.
    When ``open_t_trades``, ``recent_t_trades``, ``t_summary``, or ``recent_txns`` are provided, the signal,
    push rule, and reason incorporate in-progress T operations, T+1 remaining sellable quota, and trade history.
    """
    mkt = str(market or "").lower()
    if mkt not in ("cn", "hk", "us"):
        return None
    if last_price is None or float(last_price) <= 0:
        return None

    from datetime import date as _date

    cur_px = float(last_price)
    snap = snap or {}
    atr_pct = snap.get("atr_pct")
    trend = snap.get("trend")
    vwap = snap.get("intraday_vwap")
    day_open = snap.get("intraday_open")
    prev_close = snap.get("intraday_prev_close")
    pivot_p = snap.get("pivot_p")
    pivot_s1 = snap.get("pivot_s1")
    pivot_r1 = snap.get("pivot_r1")
    today_str = now_dt.date().isoformat() if now_dt is not None else _date.today().isoformat()

    if vwap and float(vwap) > 0:
        anchor = float(vwap)
        anchor_source = "分时均价"
    elif day_open and float(day_open) > 0:
        anchor = float(day_open)
        anchor_source = "今开"
    elif prev_close and float(prev_close) > 0:
        anchor = float(prev_close)
        anchor_source = "昨收"
    elif pivot_p and float(pivot_p) > 0:
        anchor = float(pivot_p)
        anchor_source = "枢轴价"
    else:
        return None

    # Dynamic T band based on 20-day ATR% (clamped to 1.5%..3.5%)
    if atr_pct is not None and float(atr_pct) > 0:
        atr_f = float(atr_pct)
        band_pct = round(max(1.5, min(3.5, atr_f * 0.6)), 2)
    else:
        atr_f = None
        band_pct = 1.8

    t_buy_price = round(anchor * (1.0 - band_pct / 100.0), 3)
    t_sell_price = round(anchor * (1.0 + band_pct / 100.0), 3)
    outer_band_pct = round(min(5.5, band_pct * 1.5), 2)
    t_buy_low = round(anchor * (1.0 - outer_band_pct / 100.0), 3)
    t_buy_high = t_buy_price
    if pivot_s1 is not None and float(pivot_s1) > 0:
        s1_f = round(float(pivot_s1), 3)
        if t_buy_high < s1_f <= round(anchor * 0.99, 3):
            t_buy_high = s1_f
        elif round(anchor * 0.945, 3) <= s1_f < t_buy_low:
            t_buy_low = s1_f
    if t_buy_low >= t_buy_high:
        t_buy_low = round(t_buy_high * 0.992, 3)

    t_sell_low = t_sell_price
    t_sell_high = round(anchor * (1.0 + outer_band_pct / 100.0), 3)
    if pivot_r1 is not None and float(pivot_r1) > 0:
        r1_f = round(float(pivot_r1), 3)
        if round(anchor * 1.01, 3) <= r1_f < t_sell_low:
            t_sell_low = r1_f
        elif t_sell_high < r1_f <= round(anchor * 1.055, 3):
            t_sell_high = r1_f
    if t_sell_high <= t_sell_low:
        t_sell_high = round(t_sell_low * 1.008, 3)

    t_buy_range = f"{t_buy_low}~{t_buy_high}"
    t_sell_range = f"{t_sell_low}~{t_sell_high}"
    anchor_disp = round(anchor, 3)
    vwap_dev_pct = round((cur_px / anchor - 1.0) * 100.0, 2)

    # 1. Suitability gate
    if atr_f is not None and atr_f < 1.5:
        suitability = "low_vol"
        suitability_label = f"低波动不宜做T（ATR {atr_f:.1f}%）"
    elif mkt == "cn" and has_position and float(shares or 0) < 200:
        suitability = "small_pos"
        suitability_label = "底仓不足200股不宜做T"
    elif trend == "空头":
        suitability = "reverse_only"
        suitability_label = "空头仅宜反T"
    else:
        suitability = "good"
        suitability_label = "适合做T"

    # A-share late-session positive-T guard (after 14:30 CST, buying cannot be sold same day due to T+1)
    late_buy_blocked = False
    if mkt == "cn" and now_dt is not None:
        hhmm = now_dt.hour * 100 + now_dt.minute
        if 1430 <= hhmm <= 1505:
            late_buy_blocked = True

    hit_buy_zone = (vwap_dev_pct <= -band_pct) or (
        pivot_s1 is not None and cur_px <= float(pivot_s1) and vwap_dev_pct <= -1.0
    )
    hit_sell_zone = (vwap_dev_pct >= band_pct) or (
        pivot_r1 is not None and cur_px >= float(pivot_r1) and vwap_dev_pct >= 1.0
    )

    # Paired target prices:
    # - t_buyback_target: buy-back target after selling high (reverse T)
    # - t_sell_target: take-profit sell target after buying low (positive T)
    if hit_sell_zone:
        t_buyback_target = round(max(anchor_disp, cur_px * (1.0 - band_pct / 100.0)), 3)
        if t_buyback_target >= cur_px:
            t_buyback_target = round(cur_px * (1.0 - band_pct / 100.0), 3)
    else:
        t_buyback_target = anchor_disp

    if hit_buy_zone:
        t_sell_target = round(min(anchor_disp, cur_px * (1.0 + band_pct / 100.0)), 3)
        if t_sell_target <= cur_px:
            t_sell_target = round(cur_px * (1.0 + band_pct / 100.0), 3)
    else:
        t_sell_target = anchor_disp

    # --- In-progress T trades & historical trade context ---
    open_list = list(open_t_trades or [])
    closed_t_list = list(recent_t_trades or [])
    txn_list = list(recent_txns or [])

    open_reverse = [t for t in open_list if str(t.get("direction") or "reverse") == "reverse"]
    open_positive = [t for t in open_list if str(t.get("direction") or "reverse") != "reverse"]
    open_reverse_shares = round(sum(float(t.get("shares") or 0) for t in open_reverse), 4)
    open_positive_shares = round(sum(float(t.get("shares") or 0) for t in open_positive), 4)
    open_reverse_hit = any(
        float(t.get("target_price") or 0) > 0 and cur_px <= float(t["target_price"])
        for t in open_reverse
    )
    open_positive_hit = any(
        float(t.get("target_price") or 0) > 0 and cur_px >= float(t["target_price"])
        for t in open_positive
    )
    rev_primary = (
        max(open_reverse, key=lambda t: float(t.get("target_price") or 0))
        if open_reverse
        else None
    )
    pos_primary = (
        min(
            open_positive,
            key=lambda t: float(t.get("target_price") or 1e12),
        )
        if open_positive
        else None
    )

    today_closed_t = [t for t in closed_t_list if str(t.get("trade_date") or "")[:10] == today_str]
    today_closed_t_count = len(today_closed_t)
    today_closed_t_shares = round(sum(float(t.get("shares") or 0) for t in today_closed_t), 4)
    today_closed_t_profit = round(sum(float(t.get("net_profit") or 0) for t in today_closed_t), 2)

    # Identify today's T+1 locked buys (excluding a single default "首次买入" import row)
    is_single_initial_import = (
        len(txn_list) == 1
        and str(txn_list[0].get("side") or "") == "buy"
        and str(txn_list[0].get("txn_date") or "")[:10] == today_str
        and str(txn_list[0].get("note") or "").strip() in ("", "首次买入")
    )
    today_buy_locked_shares = 0.0
    today_sell_shares = 0.0
    if not is_single_initial_import:
        for tx in txn_list:
            if str(tx.get("txn_date") or "")[:10] != today_str:
                continue
            if str(tx.get("side") or "") == "buy":
                today_buy_locked_shares += float(tx.get("shares") or 0)
            elif str(tx.get("side") or "") == "sell":
                today_sell_shares += float(tx.get("shares") or 0)
    today_buy_locked_shares = round(today_buy_locked_shares, 4)
    today_sell_shares = round(today_sell_shares, 4)

    last_txn_brief: dict | None = None
    if txn_list and not is_single_initial_import:
        lt = txn_list[0]
        last_txn_brief = {
            "side": str(lt.get("side") or ""),
            "shares": round(float(lt.get("shares") or 0), 4),
            "price": round(float(lt.get("price") or 0), 4),
            "txn_date": str(lt.get("txn_date") or "")[:10],
            "note": str(lt.get("note") or ""),
        }

    base_shares = float(shares or 0)
    if has_position:
        if mkt == "cn":
            available_t_shares = round(
                max(0.0, base_shares - today_buy_locked_shares - open_reverse_shares - today_closed_t_shares),
                4,
            )
            quota_exhausted = available_t_shares < 100
        else:
            available_t_shares = round(max(0.0, base_shares - open_reverse_shares), 4)
            quota_exhausted = available_t_shares <= 0
    else:
        available_t_shares = 0.0
        quota_exhausted = False

    hist_t_count = int((t_summary or {}).get("count") or 0)
    hist_t_win_count = int((t_summary or {}).get("win_count") or 0)
    hist_t_total_profit = round(float((t_summary or {}).get("total_profit") or 0), 2)
    hist_t_win_rate_pct = (
        round(hist_t_win_count / hist_t_count * 100.0, 1) if hist_t_count > 0 else None
    )
    low_win_rate_warn = bool(
        hist_t_count >= 3 and ((hist_t_win_rate_pct or 0.0) < 40.0 or hist_t_total_profit < 0)
    )

    context_parts: list[str] = []
    if open_reverse and rev_primary is not None:
        r_px = float(rev_primary.get("sell_price") or 0)
        r_tgt = float(rev_primary.get("target_price") or 0)
        context_parts.append(f"在途反T {open_reverse_shares:g}股（卖@{r_px}→接回≤{r_tgt}）")
    if open_positive and pos_primary is not None:
        p_px = float(pos_primary.get("buy_price") or 0)
        p_tgt = float(pos_primary.get("target_price") or 0)
        context_parts.append(f"在途正T {open_positive_shares:g}股（买@{p_px}→高抛≥{p_tgt}）")
    if has_position and (today_buy_locked_shares > 0 or open_reverse_shares > 0 or today_closed_t_shares > 0):
        context_parts.append(f"今日剩余可T底仓 {available_t_shares:g}股")
    if today_closed_t_count > 0:
        context_parts.append(f"今日已闭环做T {today_closed_t_count}次（{today_closed_t_profit:+.2f}元）")
    if today_buy_locked_shares > 0 and mkt == "cn":
        context_parts.append(f"今日新买 {today_buy_locked_shares:g}股（T+1锁定）")
    if today_sell_shares > 0:
        context_parts.append(f"今日已减仓 {today_sell_shares:g}股")
    if last_txn_brief:
        side_cn = "买入" if last_txn_brief["side"] == "buy" else "卖出"
        dt_short = last_txn_brief["txn_date"][5:] if len(last_txn_brief["txn_date"]) >= 10 else last_txn_brief["txn_date"]
        context_parts.append(f"最近{side_cn} {last_txn_brief['price']}({dt_short})")
    if hist_t_count > 0:
        wr_txt = f"胜率{hist_t_win_rate_pct:.0f}%" if hist_t_win_rate_pct is not None else ""
        hist_str = f"历史做T {hist_t_count}次（{wr_txt}，累计{hist_t_total_profit:+.2f}元）"
        if low_win_rate_warn:
            hist_str += "，近期胜率偏低宜控仓"
        context_parts.append(hist_str)
    context_summary_line = " · ".join(context_parts)
    history_suffix = f"；{context_summary_line}" if context_summary_line else ""

    push_rule: str | None = None
    if suitability in ("low_vol", "small_pos"):
        signal = "unsuitable"
        tone = "neutral"
        label = f"⏸️ {suitability_label}"
        reason = (
            f"日均振幅仅 {atr_f:.1f}%（<1.5%），扣税费滑点后做 T 性价比低"
            if suitability == "low_vol" and atr_f is not None
            else "A 股 T+1 做 T 至少需要 200 股底仓，当前份数不足"
        )
    elif hit_buy_zone:
        if open_reverse and rev_primary is not None:
            r_entry = float(rev_primary.get("sell_price") or 0)
            r_tgt = float(rev_primary.get("target_price") or 0)
            r_qty = float(rev_primary.get("shares") or 0)
            r_est = round((r_entry - cur_px) * r_qty, 2)
            if open_reverse_hit:
                signal = "t_buyback"
                tone = "good"
                label = "🟢 反T接回区间（在途单已到目标）"
                push_rule = None  # already pushed by evaluate_open_t_trades ("做T接回")
                reason = (
                    f"现价 {cur_px} 已达在途反T接回目标 ≤{r_tgt}（已卖 {r_qty:g}股 @{r_entry}，预计赚 {r_est:+.2f}元），"
                    f"请优先接回闭环该笔反T，勿重复另开正T"
                )
            elif cur_px < r_entry:
                signal = "t_buyback"
                tone = "good"
                label = "🟢 反T分批接回观察"
                push_rule = "intraday_t_buyback"
                reason = (
                    f"当前有在途反T（已卖 {r_qty:g}股 @{r_entry}，目标接回 ≤{r_tgt}），"
                    f"现价 {cur_px} 已入日内买入区间 {t_buy_range}（预计可赚 {r_est:+.2f}元），"
                    f"可优先分批接回该笔反T，勿重复另开正T"
                )
            else:
                signal = "t_buyback"
                tone = "neutral"
                label = "⏳ 反T待接回（现价高于卖价）"
                push_rule = None
                reason = (
                    f"当前有在途反T（已卖 {r_qty:g}股 @{r_entry}，目标接回 ≤{r_tgt}），"
                    f"现价 {cur_px} 虽入日内买入区间 {t_buy_range}，但仍高于反T卖价，暂不建议亏价接回或另开正T"
                )
        elif open_positive and pos_primary is not None:
            p_entry = float(pos_primary.get("buy_price") or 0)
            p_tgt = float(pos_primary.get("target_price") or 0)
            p_qty = float(pos_primary.get("shares") or 0)
            signal = "t_hold_open"
            tone = "warn"
            label = "⚠️ 已有在途正T：暂停重复低吸"
            push_rule = None
            reason = (
                f"当前已有在途正T（已买 {p_qty:g}股 @{p_entry}，目标高抛 ≥{p_tgt}），"
                f"现价 {cur_px} 虽入买入区间 {t_buy_range}，建议先观察或处理已有在途正T，避免连续低吸变成被动重仓"
            )
        elif quota_exhausted:
            signal = "t_quota_used"
            tone = "neutral"
            label = "⏸️ 今日可T底仓已用完"
            push_rule = None
            reason = (
                f"现价 {cur_px} 已入买入区间 {t_buy_range}，但今日可卖T+1底仓仅剩 {available_t_shares:g}股，"
                f"今日无法完成正T闭环，暂停低吸提醒{history_suffix}"
            )
        elif trend == "空头":
            signal = "avoid_knife"
            tone = "warn"
            label = "⚠️ 急跌偏离均价但属空头：慎做正T"
            reason = (
                f"现价 {cur_px} 低于{anchor_source} {anchor_disp}（{vwap_dev_pct:+.2f}%），"
                f"但趋势偏空，防接飞刀，仅等急拉至卖出区间 {t_sell_range} 做反T，接回目标价 {t_buyback_target}（买入区间 {t_buy_range}）{history_suffix}"
            )
        elif late_buy_blocked:
            signal = "late_skip"
            tone = "neutral"
            label = "⏰ 尾盘低位：14:30后慎做A股正T"
            reason = (
                f"现价 {cur_px} 已入买入区间 {t_buy_range}（卖出区间 {t_sell_range} · 接回目标价 {t_buyback_target}），"
                f"但临近收盘 T+1 当日无法卖出，避免被动加仓{history_suffix}"
            )
        else:
            signal = "t_buy"
            tone = "good"
            label = "🟢 正T低吸时机"
            push_rule = "intraday_t_buy"
            s1_txt = f" · 近支撑 S1({pivot_s1})" if pivot_s1 and cur_px <= float(pivot_s1) * 1.005 else ""
            reason = (
                f"现价 {cur_px} 低于{anchor_source} {anchor_disp}（{vwap_dev_pct:+.2f}%）{s1_txt}，"
                f"买入区间 {t_buy_range}（轻仓 ≤35% 正T低吸），"
                f"高抛目标价 {t_sell_target}（卖出区间 {t_sell_range} · 反T接回目标价 {t_buyback_target}）{history_suffix}"
            )
    elif hit_sell_zone:
        if open_positive and pos_primary is not None:
            p_entry = float(pos_primary.get("buy_price") or 0)
            p_tgt = float(pos_primary.get("target_price") or 0)
            p_qty = float(pos_primary.get("shares") or 0)
            p_est = round((cur_px - p_entry) * p_qty, 2)
            if open_positive_hit:
                signal = "t_take_profit"
                tone = "warn"
                label = "🟠 正T高抛区间（在途单已到目标）"
                push_rule = None  # already pushed by evaluate_open_t_trades ("做T高抛")
                reason = (
                    f"现价 {cur_px} 已达在途正T高抛目标 ≥{p_tgt}（已买 {p_qty:g}股 @{p_entry}，预计赚 {p_est:+.2f}元），"
                    f"请优先高抛了结该笔正T，而非另开反T"
                )
            elif cur_px > p_entry:
                signal = "t_take_profit"
                tone = "warn"
                label = "🟠 正T分批高抛观察"
                push_rule = "intraday_t_take_profit"
                reason = (
                    f"当前有在途正T（已买 {p_qty:g}股 @{p_entry}，目标高抛 ≥{p_tgt}），"
                    f"现价 {cur_px} 已入日内卖出区间 {t_sell_range}（预计可赚 {p_est:+.2f}元），"
                    f"可优先分批高抛了结该笔正T，而非另开反T"
                )
            else:
                signal = "t_take_profit"
                tone = "neutral"
                label = "⏳ 正T待高抛（现价低于买价）"
                push_rule = None
                reason = (
                    f"当前有在途正T（已买 {p_qty:g}股 @{p_entry}，目标高抛 ≥{p_tgt}），"
                    f"现价 {cur_px} 虽入日内卖出区间 {t_sell_range}，但仍低于正T买价，暂不建议亏价了结或另开反T"
                )
        elif quota_exhausted:
            signal = "t_quota_used"
            tone = "neutral"
            label = "⏸️ 底仓已在途反T中" if open_reverse else "⏸️ 今日可T底仓已用完"
            push_rule = None
            reason = (
                f"现价 {cur_px} 虽入卖出区间 {t_sell_range}，但今日剩余可卖底仓仅 {available_t_shares:g}股，"
                f"暂停追加反T高抛{history_suffix}"
            )
        else:
            signal = "t_sell"
            tone = "warn"
            label = "🟠 反T高抛时机（已有在途反T）" if open_reverse else "🟠 反T高抛时机"
            push_rule = "intraday_t_sell"
            r1_txt = f" · 近压力 R1({pivot_r1})" if pivot_r1 and cur_px >= float(pivot_r1) * 0.995 else ""
            open_rev_prefix = ""
            if open_reverse and rev_primary is not None:
                open_rev_prefix = (
                    f"已有在途反T {open_reverse_shares:g}股（卖@{float(rev_primary.get('sell_price') or 0)}待接回），"
                    f"剩余可卖 {available_t_shares:g}股，若继续高抛请控仓；"
                )
            reason = (
                f"{open_rev_prefix}现价 {cur_px} 高于{anchor_source} {anchor_disp}（{vwap_dev_pct:+.2f}%）{r1_txt}，"
                f"卖出区间 {t_sell_range}（先高抛部分底仓），"
                f"接回目标价 {t_buyback_target}（买入区间 {t_buy_range}）{history_suffix}"
            )
    else:
        signal = "wait"
        tone = "neutral"
        label = f"⚡ {suitability_label}"
        reason = (
            f"{anchor_source} {anchor_disp}（偏离 {vwap_dev_pct:+.2f}%）"
            f"· 买入区间 {t_buy_range} / 卖出区间 {t_sell_range} · 接回目标价 {t_buyback_target}{history_suffix}"
        )

    return {
        "market": mkt,
        "suitability": suitability,
        "suitability_label": suitability_label,
        "signal": signal,
        "label": label,
        "tone": tone,
        "reason": reason,
        "push_rule": push_rule,
        "anchor_source": anchor_source,
        "anchor_price": anchor_disp,
        "vwap_dev_pct": vwap_dev_pct,
        "band_pct": band_pct,
        "t_buy_price": t_buy_price,
        "t_sell_price": t_sell_price,
        "t_buy_low": t_buy_low,
        "t_buy_high": t_buy_high,
        "t_sell_low": t_sell_low,
        "t_sell_high": t_sell_high,
        "t_buy_range": t_buy_range,
        "t_sell_range": t_sell_range,
        "t_buyback_target": t_buyback_target,
        "t_sell_target": t_sell_target,
        "pivot_s1": pivot_s1,
        "pivot_r1": pivot_r1,
        "atr_pct": atr_f,
        "t_context": {
            "available_t_shares": available_t_shares,
            "today_buy_locked_shares": today_buy_locked_shares,
            "today_sell_shares": today_sell_shares,
            "today_closed_t_count": today_closed_t_count,
            "today_closed_t_shares": today_closed_t_shares,
            "today_closed_t_profit": today_closed_t_profit,
            "open_reverse_count": len(open_reverse),
            "open_reverse_shares": open_reverse_shares,
            "open_positive_count": len(open_positive),
            "open_positive_shares": open_positive_shares,
            "hist_t_count": hist_t_count,
            "hist_t_win_rate_pct": hist_t_win_rate_pct,
            "hist_t_total_profit": hist_t_total_profit,
            "low_win_rate_warn": low_win_rate_warn,
            "last_txn": last_txn_brief,
            "summary_line": context_summary_line,
        },
    }


def evaluate_open_t_trades(holding: dict, *, now_dt=None) -> list[dict]:
    """Evaluate open half-leg T trades (e.g. reverse-T sold waiting to buy back, or positive-T bought waiting to sell)."""
    open_list = holding.get("open_t_trades") or []
    if not open_list:
        return []
    last_price = holding.get("last_price")
    cur_px = float(last_price) if last_price is not None and float(last_price) > 0 else None
    mkt = str(holding.get("market") or "cn").lower()

    results: list[dict] = []
    for t in open_list:
        direction = str(t.get("direction") or "reverse")
        qty = float(t.get("shares") or 0)
        tgt = float(t.get("target_price") or 0)
        entry_px = float(t.get("sell_price") or 0) if direction == "reverse" else float(t.get("buy_price") or 0)
        dist_pct = round((tgt / cur_px - 1.0) * 100.0, 2) if (cur_px and tgt > 0) else None

        if direction == "reverse":
            hit = bool(cur_px is not None and tgt > 0 and cur_px <= tgt)
            est_profit = round((entry_px - cur_px) * qty, 2) if cur_px is not None else None
            op = "≤"
            if hit:
                status = "hit"
                tone = "good"
                label = "🟢 反T接回买点到达"
                summary = f"现价 {cur_px} ≤ 目标接回价 {tgt}（卖价 {entry_px} × {qty:g}股，预计赚 {est_profit:+.2f}元）"
            else:
                status = "waiting"
                tone = "neutral"
                label = "⏳ 反T待接回"
                d_txt = f"还差 {dist_pct:+.1f}%" if dist_pct is not None else ""
                summary = f"已卖 {qty:g}股 @ {entry_px} → 目标接回 {op}{tgt}（{d_txt}）"
        else:
            hit = bool(cur_px is not None and tgt > 0 and cur_px >= tgt)
            est_profit = round((cur_px - entry_px) * qty, 2) if cur_px is not None else None
            op = "≥"
            if hit:
                status = "hit"
                tone = "warn"
                label = "🟠 正T高抛卖点到达"
                summary = f"现价 {cur_px} ≥ 目标高抛价 {tgt}（买价 {entry_px} × {qty:g}股，预计赚 {est_profit:+.2f}元）"
            else:
                status = "waiting"
                tone = "neutral"
                label = "⏳ 正T待高抛"
                d_txt = f"还差 {dist_pct:+.1f}%" if dist_pct is not None else ""
                summary = f"已买 {qty:g}股 @ {entry_px} → 目标高抛 {op}{tgt}（{d_txt}）"

        eod_warn = False
        days_open = 0
        if t.get("trade_date"):
            try:
                from datetime import date as _date
                ref_day = now_dt.date() if now_dt is not None else _date.today()
                days_open = max(0, (ref_day - _date.fromisoformat(str(t["trade_date"])[:10])).days)
            except ValueError:
                days_open = 0
        if days_open > 0:
            label = f"{label}（跨日{days_open}天）"
        if mkt == "cn" and not hit and now_dt is not None:
            hhmm = now_dt.hour * 100 + now_dt.minute
            if 1440 <= hhmm <= 1500 and str(t.get("trade_date") or "") == now_dt.date().isoformat():
                eod_warn = True

        results.append({
            "id": t["id"],
            "direction": direction,
            "shares": qty,
            "entry_price": entry_px,
            "target_price": tgt,
            "trade_date": t.get("trade_date"),
            "note": t.get("note") or "",
            "distance_pct": dist_pct,
            "est_profit": est_profit,
            "hit": hit,
            "eod_warn": eod_warn,
            "status": status,
            "tone": tone,
            "label": label,
            "summary": summary,
        })
    return results
